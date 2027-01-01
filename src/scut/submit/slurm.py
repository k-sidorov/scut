"""Submitting a task set to Slurm: quota-aware, chunked, and block-aligned.

Behaviours worth knowing about, because they are what stop a submission from
quietly corrupting a comparison:

* **Batches are rounded down to whole per-input blocks.**  ``tasks.py`` emits an
  input's variants adjacently so both arms of a comparison share a job array and
  a node pool; chunking at an arbitrary boundary would split some inputs back
  across two arrays and reintroduce exactly the confound that ordering removes.
* **State is persisted after every batch**, not at the end.  A crash during
  batch 3 of 5 must not lose the record of batches 1-2 -- those jobs are already
  queued, and a lost record means resubmitting them on top.
* **Nor is a batch lost between sbatch and that record.**  Once sbatch has
  accepted an array, its tasks are queued whatever happens to scut, so until
  ``tasks.json`` says so: Ctrl-C, a dropped ssh session (SIGHUP) and SIGTERM
  are held (`signals_deferred`) and act once the record is written; and a
  write that fails (home over quota, a filesystem error) leaves the job ids in
  ``<campaign>/unrecorded/<array>.json``, which the next ``scut submit``
  records before it submits anything (`UnrecordedBatch`).  Without this, the
  next submit would queue the same tasks again, and two runs of one task would
  share a run directory.  SIGKILL, the OOM killer or a crashed login node
  still lose the record; they are rare, and the remedy would be looking the
  array up in Slurm by its name before submitting again.
* **One run per task set at a time:** the submission holds ``tasks.json.lock``
  around its batches; a second finds it locked and does nothing.
* **Nothing is submitted against changed dependencies.**  Every declared one is
  fingerprinted again, under the lock, and compared with the build's record
  (see `scut.dependencies`): a campaign submitted in rounds over days must not
  run its later rounds against another build.
* **Nor does anything run against them later.**  Each run checks the ``file``
  dependencies and the wrapper again, before and after it runs, and
  `run_one` checks the scut that the node imported against the one that
  submitted; a change halts the campaign (`scut.halt`).  A halted run raises
  in `run_one`, so Slurm records it ``FAILED``; ``reconcile`` puts its task
  back to ``pending``, and a halted campaign is resumed here, once what
  halted it is restored, or refused.
* **A finished campaign is noticed here**: once ``reconcile`` has settled the
  last ``submitted`` task, ``campaign.finished`` is emitted (`scut.alerts`).
* **Each array is named after its campaign and its range of tasks**, and mails
  on failure (or always) when the user's alerts.toml asks for it: Slurm's job
  mail is the push that needs no network on the nodes.
* **The last task of an array, and of the campaign, says so from the node**
  (`run_one`, `scut.tally`): ``array.finished`` and ``campaign.finished``
  alerts, which the user's ``[mail]`` channel sends at once.  So does the
  first task to start: ``campaign.started`` (`report_start`), since arrays can
  wait in the queue for hours and the user wants to know when they stop.
* **A ``[postprocess]`` hook is one more job, attached last** (`attach_postprocess`,
  `scut.postprocess`): the ``scut submit`` that leaves nothing pending queues it
  with ``--dependency=afterany`` on the arrays still live, holding back one slot
  of the quota for it.  Work submitted later cancels one that has not ended
  (`cancel_stale_postprocess`) and has a new one attached after it.  The job
  (`run_postprocess`) reads every outcome when it starts and writes them into
  one ``summary.json``; then, halted or with a task that has no outcome, it
  runs no command.  Every campaign gets the job, for its summary, unless its
  config turns the summary off and names no command.
* **A failed run fails in Slurm too**: `run_one` raises when the wrapper exits
  nonzero, so ``sacct`` says ``FAILED`` and Slurm's FAIL mail fires.
* **A run goes on to its time limit.**  submitit asks Slurm for ``SIGUSR2``
  90 s before the limit, and its handler for it ended the job there, up to
  150 s early, with the run unrecorded; a job that got it before submitit's
  Python had started died of it (#59).  So the signal goes to the batch shell
  only, which ignores it (`TIME_LIMIT_SIGNAL`, `BATCH_SETUP`), and nothing in
  the job step gets it; `run_one` replaces submitit's handler all the same.
* **A run cut off by Slurm is told so**, and keeps its outcome: at the time
  limit Slurm sends ``SIGTERM`` only to the process srun started, `run_one`'s,
  so `run_one` passes it on to the wrapper's process group, and the wrapper
  has ``KillWait`` to write ``outcome.json``.  Before, submitit only logged
  it, and ``SIGKILL`` ended the run unrecorded.
* **A requeued task keeps each attempt** (#71).  Slurm may send a running task
  back to the queue (preemption, ``scontrol requeue``) and then runs it again
  with the same arguments, in the same run dir.  `run_one` first moves what
  the earlier attempt left (``stdout``, ``stderr``, ``events/``,
  ``outcome.json``, the products) into ``attempts/<n>/``, so the run dir
  holds the attempt that is running and a rerun still never overwrites; the
  new ``outcome.json`` says ``restarts``.  That is all scut does for a
  requeue: it is not full support.  The attempt that was sent back reported
  its end like any signalled one, so the array may be announced finished
  while the task is still to run, and the restart is logged as a warning that
  says so.  An attempt cannot tell a requeue from a time limit or ``scancel``
  (all three are a SIGTERM, and on M3 ``JobState`` is ``COMPLETING`` in each);
  a check on ``scontrol`` was tried and dropped (see #71).  Untested under a
  real preemption: no cluster scut is used on is known to
  preempt its users' jobs.
* **A cap on running tasks chains the arrays.**  ``--array=...%N`` limits one
  array, and a large campaign has several, so under ``[slurm] max_running``
  (by default for GPU campaigns) each waits for the one before it
  (``--dependency=afterany``).  Slots idle while an array's last tasks finish.
* **The quota is read, not assumed.**  Submitting past ``MaxSubmitPU`` fails the
  whole ``sbatch``, so ``scut submit`` is designed to be run repeatedly: each
  run drains as much of the backlog as the quota allows.  It is the limit of
  the first level of Slurm's hierarchy that defines it, as Slurm takes it
  (`scut.limits`): the partition's QOS, the job's QOS, the account's
  association.  The first QOS that sets one, which is all scut did before a
  site with several QOS per user showed it to be a guess, remains the
  fall-back where no association can be read.
"""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import MISSING, dataclass, fields, replace
from pathlib import Path
from typing import Any

from loguru import logger

from scut import abort, alerts, clock, halt, postprocess, slurm_steps
from scut import limits as limits_mod
from scut.config import Refusal, ScutError
from scut.model import (
    ResourceLimits,
    ResourceLimitsTable,
    SlurmSpec,
    SlurmTable,
    Task,
    TaskRef,
    TasksFile,
    WrapperInvocation,
)
from scut.products import Found, read_outcome, reconcile
from scut.tasks import task_argv
from scut.wrap import (
    HALT_EXIT,
    OUTCOME_FILE,
    UNREADABLE_EXIT,
    restart_count,
    write_outcome,
    write_skipped_outcome,
    write_summary_only_outcome,
    write_unstarted_outcome,
)

from .common import (
    LOCKED,
    check_wrapper_python,
    pending_tasks,
    persist,
    start_one,
    task_lock,
    write_json,
)

#: What stops ``scut submit`` from outside: Ctrl-C, a dropped ssh session, a
#: kill.  Held from sbatch until the batch is recorded (`signals_deferred`).
DEFERRED_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)


#: submitit's ``--signal``, which it always sets, overridden: ``B:`` sends it
#: to the batch shell only, not to the job step (``sbatch --signal``), where
#: `BATCH_SETUP` ignores it.  Measured on DelftBlue, 2026-11-10: with ``B:``
#: no process of the step got anything.  The 90 s are submitit's default,
#: kept so that the script still says what it always said.
TIME_LIMIT_SIGNAL = "B:USR2@90"
#: Lines submitit puts in the batch script before ``srun``.  Unhandled,
#: ``SIGUSR2`` ends the batch shell, and the job with it.  An ignored signal
#: stays ignored in ``srun``, which the shell starts; the step's processes
#: are started by Slurm, not by ``srun``, and should get it at its default
#: (the rehearsal under ``rehearsals/time-limit`` checks that).
BATCH_SETUP = ["trap '' USR2"]


@contextmanager
def signals_deferred() -> Iterator[None]:
    """Hold `DEFERRED_SIGNALS` for the block; one that arrives meanwhile acts
    as soon as it ends, as it would have (Ctrl-C raises, SIGHUP kills).

    Blocked, not ignored: the signal stays pending in the kernel, so nothing
    the user asked for is dropped, only delayed until the batch is on record.
    sbatch, started inside, inherits the mask: a Ctrl-C does not cut it off
    half-way either.
    """
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, DEFERRED_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@dataclass(frozen=True, slots=True)
class UnrecordedBatch:
    """``<campaign>/unrecorded/<array>.json``: an array sbatch accepted when
    ``tasks.json`` could not be written.  The next ``scut submit`` records its
    job ids and deletes it (`settle_unrecorded`)."""

    #: The array's job id, and the file's name.
    array: str
    #: Its name, as ``squeue`` shows it (`array_name`).
    name: str
    #: When it was submitted, ``clock.iso``.
    at: str
    #: Task id -> its job id, in submission order.
    jobs: dict[str, str]

    def to_json(self) -> dict[str, Any]:
        return {"array": self.array, "name": self.name, "at": self.at, "jobs": self.jobs}

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> UnrecordedBatch:
        return cls(
            array=str(record["array"]),
            name=str(record.get("name", "")),
            at=str(record.get("at", "")),
            jobs={str(k): str(v) for k, v in record["jobs"].items()},
        )


def unrecorded_dir(tasks_path: Path) -> Path:
    return tasks_path.parent / "unrecorded"


def settle_unrecorded(data: TasksFile, tasks_path: Path) -> None:
    """Record the job ids of arrays a failed write left out of ``tasks.json``,
    then delete their files.  Under the lock, before anything is submitted."""
    found = sorted(unrecorded_dir(tasks_path).glob("*.json"))
    if not found:
        return
    by_id = {t["id"]: t for t in data["tasks"]}
    for path in found:
        batch = UnrecordedBatch.from_json(json.loads(path.read_text()))
        for task_id, job_id in batch.jobs.items():
            task = by_id.get(task_id)
            if task is not None and task["status"] == "pending":
                task["status"], task["slurm_job_id"] = "submitted", job_id
        logger.warning(
            f"recorded array {batch.name} (job {batch.array}, submitted {batch.at}), "
            f"which an earlier `scut submit` could not write to {tasks_path}"
        )
    persist(data, tasks_path)
    for path in found:
        path.unlink()


def record_batch(data: TasksFile, tasks_path: Path, batch: UnrecordedBatch) -> None:
    """Persist after sbatch accepted `batch`; if ``tasks.json`` cannot be
    written, keep the job ids where the next submit finds them, and stop."""
    try:
        persist(data, tasks_path)
        return
    except OSError as e:
        failure = e
    kept = unrecorded_dir(tasks_path) / f"{batch.array}.json"
    try:
        write_json(kept, batch.to_json())
    except OSError as e:
        ids = ", ".join(f"{t}={j}" for t, j in batch.jobs.items())
        raise ScutError(
            f"sbatch accepted array {batch.name} (job {batch.array}), but neither "
            f"{tasks_path} ({failure}) nor {kept} ({e}) could be written. Its tasks are "
            f"queued while tasks.json says pending, so do not run `scut submit` on this "
            f"campaign until that is resolved: free space, then cancel the array "
            f"(`scancel {batch.array}`) and submit again. Job ids: {ids}"
        ) from e
    raise ScutError(
        f"sbatch accepted array {batch.name} (job {batch.array}), but {tasks_path} "
        f"could not be written ({failure}); its job ids are kept in {kept}, and the "
        f"next `scut submit` records them before submitting anything"
    ) from failure


#: The most tasks scut puts in one array, and the cap where the cluster's
#: ``MaxArraySize`` cannot be read; a smaller ``MaxArraySize`` lowers it.
#: scut's default number of tasks per array, where ``[slurm] array_size`` sets
#: none: a choice, not a Slurm limit (Slurm's default ``MaxArraySize`` is 1001).
#: It sets how much one ``sbatch`` queues at once, and so how often
#: ``array.finished`` alerts and Slurm's array mail arrive, and how much one
#: ``scancel`` of an array takes.  The cluster's limits can only lower it.
CHUNK = 1000
FALLBACK_QUOTA = 500
#: A hook that finds tasks without an outcome looks again `SETTLE_TRIES` times,
#: `SETTLE_PAUSE` seconds apart, before deciding the campaign was cancelled.  A
#: task that has just ended on another node may not be visible yet: NFS clients
#: cache what a directory lacked for up to a minute (see `scut.tally`), and
#: 6 x 15 s is a minute and a half.  A cancelled campaign pays that once, in a
#: job that is otherwise idle; a sleep, not a poll of the file server in a loop.
SETTLE_TRIES = 7
SETTLE_PAUSE = 15  # seconds

#: ``[slurm] max_running`` for a GPU campaign that sets none.  A research
#: account on DelftBlue may run 64 jobs and has no cap on GPUs beyond that
#: (``sacctmgr``, 2026-12-30), enough to hold a whole GPU partition.  A
#: judgement, not a site's rule.
GPU_MAX_RUNNING = 8


def _query(argv: list[str]) -> str:
    """One query's output; ``""`` if it failed (the rest of the hierarchy, or
    the old first-QOS rule, still gives an answer)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise ScutError(f"{argv[0]} not found; please check your Slurm configuration") from None
    if r.returncode != 0:
        logger.debug(f"{' '.join(argv)} exited {r.returncode}: {r.stderr.strip()}")
        return ""
    return r.stdout


def cluster_config() -> str:
    """``scontrol show config``, for the limits on array size; ``""`` if it fails."""
    return _query(limits_mod.CONFIG_QUERY)


def array_cap(spec: SlurmSpec) -> limits_mod.ArraySize:
    """The tasks per array for `spec`'s campaign (see `limits.array_size`)."""
    return limits_mod.array_size(spec.array_size, CHUNK, cluster_config())


def read_limits(spec: SlurmSpec, account: str | None) -> limits_mod.Limits:
    """The limits that apply to `spec`'s jobs, charged to `account`; see
    `scut.limits`.  Four queries, each once."""
    user = getpass.getuser()
    partitions = limits_mod.parse_partitions(_query(limits_mod.partition_query(spec.partition)))
    return limits_mod.resolve(
        limits_mod.parse_qos(_query(limits_mod.QOS_QUERY)),
        limits_mod.parse_associations(_query(limits_mod.assoc_query(user))),
        limits_mod.parse_account_limits(_query(limits_mod.account_limits_query(user))),
        next((p for p in partitions if p.name == spec.partition), None),
        account=account,
        configured_qos=spec.qos,
    )


def charged_account(spec: SlurmSpec) -> str | None:
    """The account the jobs are charged to: the config's, else the user's
    default, which Slurm uses then; None if neither can be read."""
    if spec.account:
        return spec.account
    query = limits_mod.default_account_query(getpass.getuser())
    return limits_mod.parse_default_account(_query(query))


def get_submit_quota(spec: SlurmSpec, time_limit_minutes: int | None = None) -> int | None:
    """How many jobs of `spec`'s may be pending or running; None if nothing
    says.  Warns about limits that will slow or stop the campaign."""
    account = charged_account(spec)
    found = read_limits(spec, account)
    if not spec.account:
        logger.info(f"no [slurm] account: Slurm charges your default, {account or 'unknown'}")
    for warning in limits_mod.warnings(found, account, time_limit_minutes):
        logger.warning(warning)
    logger.debug(f"quota: {found.submit.describe()} (job QOS: {found.job_qos.how})")
    return found.submit.value


def _array_task_count(job_id: str) -> int:
    """How many submitted jobs one squeue row stands for, as MaxSubmitPU counts them.

    A pending array remainder is a single row (``662100_[352-467%256]``) but
    every task in it counts against the quota; everything else is one job.
    """
    if "[" not in job_id:
        return 1
    spec = job_id[job_id.index("[") + 1 : job_id.rindex("]")].split("%", maxsplit=1)[0]
    count = 0
    for part in spec.split(","):
        lo, _, rest = part.partition("-")
        hi, _, step = rest.partition(":")
        count += len(range(int(lo), int(hi or lo) + 1, int(step or 1)))
    return count


def current_submitted_count() -> int:
    """Jobs of ours that count against ``MaxSubmitPU``: one ``squeue --me`` row each,
    except pending array remainders, which count as their whole task range."""
    try:
        out = subprocess.run(
            ["squeue", "--me", "--noheader", "--format=%i"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except FileNotFoundError:
        raise ScutError("squeue not found; please check your Slurm configuration") from None
    except subprocess.CalledProcessError as e:
        raise ScutError(f"squeue failed: {e.stderr.strip()}") from e
    return sum(_array_task_count(j) for j in out.split())


def missing_keys(slurm: SlurmTable, limits: ResourceLimitsTable) -> list[str]:
    """The keys a Slurm submission needs that these two tables lack, as
    ``[table].key``.  Shared by `slurm_spec` and ``scut build`` on a Slurm host,
    so that both say the same thing."""
    required = [f for f in fields(SlurmSpec) if f.default is MISSING]
    per_task = [f for f in fields(ResourceLimits) if f.default is MISSING]
    return [f"[slurm].{f.name}" for f in required if f.name not in slurm] + [
        f"[resource_limits].{f.name}" for f in per_task if f.name not in limits
    ]


def queued_array_ids() -> set[str]:
    """The array job ids of ours that ``squeue`` shows: pending, running, or
    held until their dependency ends.  One query, made when the hook is queued."""
    try:
        out = subprocess.run(
            ["squeue", "--me", "--noheader", "--format=%F"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except FileNotFoundError:
        raise ScutError("squeue not found; please check your Slurm configuration") from None
    except subprocess.CalledProcessError as e:
        raise ScutError(f"squeue failed: {e.stderr.strip()}") from e
    return set(out.split())


def _task_count(where: str, key: str, raw: object, example: int) -> int | None:
    """An optional ``[slurm]`` count of tasks, checked; `raw` is whatever TOML
    or an older ``tasks.json`` has."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise Refusal(
            f"{where}: [slurm].{key} must be a positive whole number of tasks",
            f"e.g. {key} = {example}, or {key} = ${{slurm_{key}}} with -D "
            f"(no quotes), then run `scut build` again",
        )
    return raw


def slurm_spec(data: TasksFile, tasks_path: Path) -> tuple[SlurmSpec, ResourceLimits]:
    """``[slurm]`` and ``[resource_limits]`` as recorded in `data`, checked.

    Checked here, not at build: a campaign that only ever runs locally needs
    neither table filled in.  Keys are checked for presence only; the values
    go to submitit as they were written, as they always have.
    """
    where = data.get("source_config", str(tasks_path))
    slurm, limits = data["slurm"], data["resource_limits"]
    missing = missing_keys(slurm, limits)
    if missing:
        raise Refusal(
            f"{tasks_path} cannot be submitted to Slurm: {where} has no {', '.join(missing)}",
            f"add {'them' if len(missing) > 1 else 'it'} to {where} and run `scut build` again",
        )
    # Optional, and newer than most campaigns.  A non-string would reach sbatch
    # as Python's repr of it, so it is refused rather than passed on.
    # From TOML: whatever was written there, typed or not.
    size = _task_count(where, "array_size", slurm.get("array_size"), 2000)
    max_running = _task_count(where, "max_running", slurm.get("max_running"), 16)
    gpus: object = limits.get("gpus", 0)
    if isinstance(gpus, bool) or not isinstance(gpus, int) or gpus < 0:
        raise Refusal(
            f"{where}: [resource_limits].gpus must be a positive whole number of GPUs per task",
            "e.g. gpus = 1, then run `scut build` again",
        )
    optional = {key: slurm.get(key) for key in ("account", "constraint", "qos")}
    for key, value in optional.items():
        if value is not None and not isinstance(value, str):
            raise Refusal(
                f"{where}: [slurm].{key} must be a string, as sbatch takes it",
                f'e.g. {key} = "{"amd" if key == "constraint" else "normal"}", '
                f"then run `scut build` again",
            )
    if max_running is None and gpus:
        max_running = GPU_MAX_RUNNING
    return (
        SlurmSpec(
            experiment_name=slurm["experiment_name"],
            partition=slurm["partition"],
            account=slurm.get("account"),
            constraint=slurm.get("constraint"),
            qos=slurm.get("qos"),
            array_size=size,
            max_running=max_running,
        ),
        ResourceLimits(
            time_limit_minutes=limits["time_limit_minutes"],
            cpus=limits["cpus"],
            mem_per_cpu=limits["mem_per_cpu"],
            gpus=gpus,
        ),
    )


class RunFailedError(Exception):
    """A run's wrapper exited nonzero.

    Raised by `run_one` so that Slurm records the task as ``FAILED``: submitit
    fails a task only on an exception and treats any return as success, so
    without it ``sacct`` showed failed runs as ``COMPLETED`` and
    ``--mail-type=FAIL`` never fired.  Its only argument is the exit code, so
    it pickles back to the submitting side as it was raised.
    """

    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code

    def __str__(self) -> str:
        return f"the run's wrapper exited {self.exit_code}; see its run dir's stderr"


class CampaignHaltedError(Exception):
    """Raised by `run_one` for a halted run, so that Slurm records the task
    ``FAILED`` rather than ``COMPLETED``; the next ``scut submit`` puts it back
    to ``pending`` from its ``outcome.json``."""


def run_one(
    argv: list[str], run_dir: str, ref: TaskRef | None = None, scut_sha256: str | None = None
) -> int:
    """Executed on the compute node.  Must stay picklable and dependency-light.

    With `ref` and `scut_sha256`, the scut the node imported must first be the
    one that submitted (`halt.scut_fingerprint`); otherwise the campaign halts
    and the wrapper is not started.  Both are plain values, not dataclasses: a
    class would have to exist under the same name in whatever scut the node
    imports, days later, for the job to unpickle at all.  Both have defaults
    because jobs queued by an older scut are unpickled and called by this one;
    those are not checked, and do not report their end.

    If a module of scut cannot be read on the node, the task fails
    (`UNREADABLE_EXIT`) and the campaign is not halted: that is not a change.
    A halted run raises `CampaignHaltedError` and takes no tally tickets: its
    task goes back to ``pending`` and runs again.  Any other run reports its
    end (`report_end`), so the last task of an array, or of the campaign, can
    say so, and then raises `RunFailedError` on a nonzero exit.  The wrapper
    has finished and written its ``outcome.json`` by then, which stays the
    record of what happened.
    """
    # Not left to submitit: its handler takes SIGUSR2 for the timeout of a
    # job that cannot be checkpointed and raises, which ends the job and the
    # run minutes before the limit (#59).  `TIME_LIMIT_SIGNAL` keeps it from
    # the step; this is for a SIGUSR2 that gets here all the same.  A handler
    # that does nothing, not SIG_IGN: a handler is reset when a process execs,
    # so the wrapper and the program start with the signal at its default, as
    # they would without scut; and one that logged could deadlock on the
    # logger's lock.  Never restored: a SIGUSR2 after the run would still fail
    # a finished job.
    signal.signal(signal.SIGUSR2, _ignore_signal)
    tasks = Path(ref["tasks_path"]) if ref is not None else None
    task_id = ref["task_id"] if ref is not None else None
    if ref is not None:
        report_start(ref)
    if tasks is not None and scut_sha256 is not None:
        try:
            found = halt.scut_fingerprint()
        except halt.ScutUnreadableError as e:
            # Not a halt: nothing says the scut changed, only that this node
            # cannot find out now.  The task fails, with an outcome so that the
            # next `scut submit` settles it as failed (without one it would
            # stay ``submitted``), and the rest of the campaign goes on.
            logger.error(str(e))
            Path(run_dir).mkdir(parents=True, exist_ok=True)
            write_outcome(Path(run_dir), UNREADABLE_EXIT, None, [])
            if ref is not None:
                report_end(ref, run_dir, UNREADABLE_EXIT)
            raise RunFailedError(UNREADABLE_EXIT) from e
        if found != scut_sha256:
            halt.halt_for_scut(tasks, scut_sha256, found, task_id=task_id, run_dir=run_dir)
            _alert_halt(tasks, run_dir)
            raise CampaignHaltedError(f"scut changed since this task was submitted: {tasks}")
    keep_previous_attempt(argv, Path(run_dir))
    code = _run_recorded(argv, Path(run_dir), tasks)
    if tasks is not None and code == HALT_EXIT and halt.halted_outcome(read_outcome(run_dir)):
        _alert_halt(tasks, run_dir)
        raise CampaignHaltedError(f"the campaign is halted: {halt.path(tasks)}")
    if ref is not None:
        report_end(ref, run_dir, code)
    if code != 0:
        raise RunFailedError(code)
    return code


def _run_recorded(argv: list[str], run_dir: Path, tasks: Path | None) -> int:
    """`_run_wrapper`, noticing a wrapper that never got as far as a record.

    The interpreter recorded at build is checked on the login node, which says
    nothing about the compute node: DelftBlue's 2025 Python 3.11 dies with an
    illegal instruction on its V100 nodes (2026-12-30).  Such a wrapper leaves
    no ``outcome.json``, so the task stayed ``submitted`` and nobody was told.

    A wrapper that starts writes ``argv.json`` before its program, and an
    ``outcome.json`` if it refuses to run it, so the leftovers of an earlier
    submission are removed first.  A SIGTERM is left alone: that is a
    cancelled or timed-out job, not a broken interpreter.
    """
    records = [run_dir / OUTCOME_FILE, run_dir / "argv.json"]
    for record in records:
        record.unlink(missing_ok=True)
    try:
        code = _run_wrapper(argv, str(run_dir))
    except OSError as e:  # not there, or not executable, on this node
        logger.error(f"could not start the wrapper's interpreter {argv[0]}: {e}")
        code = NOT_STARTED
    if code in (0, -signal.SIGTERM) or any(r.exists() for r in records):
        return code
    write_unstarted_outcome(run_dir, code, argv[0])
    logger.error(f"the wrapper never started under {argv[0]} (exit {code})")
    if tasks is not None:
        try:
            alerts.wrapper_unstarted(tasks, argv[0], code, run_dir)
        except Exception as e:  # the outcome is written; only the alert is lost
            logger.warning(f"could not report that the wrapper never started: {e!r}")
    return code


#: The exit code of a wrapper that could not be started at all, as a shell's.
NOT_STARTED = 127


#: Where a requeued task's earlier attempts go, under its run dir: ``attempts/0``, ...
ATTEMPTS = "attempts"


def keep_previous_attempt(argv: list[str], run_dir: Path) -> Path | None:
    """On a restart, move the previous attempt's files to ``attempts/<n>/``.  -> that dir.

    A requeued array task is the same job run again, so the wrapper would
    remove the first attempt's ``outcome.json`` and products and truncate its
    ``stdout`` and ``stderr``, and the record of what stopped it (a signal 15,
    if it had time to write one) would be gone.  Nothing is copied: a rename
    within a directory is atomic on NFS, and the files may be large.

    `n` is the lowest number not taken, so what an earlier restart kept is
    never overwritten.  Nothing is done when this is the first attempt, or
    the previous one left nothing; the products are those in `argv`'s
    ``--product`` options.  Slurm itself does not say whether the first run
    has ``SLURM_RESTART_COUNT`` 0 or none (`restart_count` takes both as 0).
    """
    if restart_count() == 0 or not run_dir.is_dir():
        return None
    names = ["stdout", "stderr", "events", OUTCOME_FILE]
    names += [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--product"]
    present = [n for n in names if (run_dir / n).exists()]
    if not present:
        return None
    number = 0
    while True:
        kept = run_dir / ATTEMPTS / str(number)
        try:
            kept.mkdir(parents=True)
            break
        except FileExistsError:
            number += 1
    for name in present:
        target = kept / name
        target.parent.mkdir(parents=True, exist_ok=True)  # a product may sit in a subdir
        (run_dir / name).rename(target)
    # A warning, not info: scut only keeps the data of a requeued task.  The
    # attempt before this one has already taken its tally tickets (scut cannot
    # tell a requeue from a time limit or `scancel` when the SIGTERM comes, #71),
    # so the array or the campaign may have been announced finished while this
    # task was still to run.  Untested under a real preemption.
    logger.warning(
        f"{run_dir}: restart {restart_count()}; the previous attempt is in {kept}. "
        f"scut keeps the earlier attempt's files but does not support requeued tasks "
        f"otherwise: that attempt has already reported its end, so an array or "
        f"campaign finished alert may have come too early"
    )
    return kept


def _ignore_signal(_signum: int, _frame: object) -> None:
    """A handler that does nothing; see `run_one`."""


def _run_wrapper(argv: list[str], run_dir: str) -> int:
    """Start the run's wrapper, pass SIGTERM on to it, and wait for it.

    At the time limit Slurm sends SIGTERM only to the process srun started,
    which is this one: on DelftBlue no other process of the step got it, the
    same process group included (measured 2026-11-10).  With this handler, a
    run cancelled by ``scancel`` keeps its outcome too (#68's rehearsal,
    2026-11-11).  submitit's handler for it only logs it.  Left at
    that, the wrapper was never told, and it and the program were killed by
    SIGKILL once ``KillWait`` was up, with no ``outcome.json``.

    So the wrapper leads its own process group, as under the local runner,
    and SIGTERM goes on to the whole group: the wrapper forwards it to the
    program as well, so the program may get it twice, as it may locally.  The
    handler only signals: one that logs could deadlock on the logger's lock.
    It is installed before the wrapper starts, so that a SIGTERM in between is
    not lost but passed on once it has started, and submitit's is back once
    the wrapper has exited.
    """
    wrapper: subprocess.Popen[bytes] | None = None  # None until it has started
    pending = False  # whether a SIGTERM came before it had

    def forward(signum: int, _frame: object) -> None:
        nonlocal pending
        if wrapper is None:
            pending = True
            return
        with contextlib.suppress(ProcessLookupError):  # the group has exited
            os.killpg(wrapper.pid, signum)

    previous = signal.signal(signal.SIGTERM, forward)
    try:
        wrapper = start_one(argv, run_dir, own_group=True)
        if pending:
            forward(signal.SIGTERM, None)
        # A handler that returns does not end the wait: Python retries it.
        return wrapper.wait()
    finally:
        signal.signal(signal.SIGTERM, previous)


def _alert_halt(tasks_path: Path, run_dir: str) -> None:
    """``campaign.halted``, from the run that halted the campaign.  The rest of a
    draining array leave it be: it exists, and the store is on a shared disk."""
    record = halt.read(tasks_path)
    if record is not None and record.run_dir == Path(run_dir):
        alerts.campaign_halted(tasks_path, record)


def report_start(ref: TaskRef) -> None:
    """The first task of the campaign to get here says that it has started.

    The tasks race for ``<version_dir>/started``, an exclusive create (`scut.tally.claim`),
    which the file server decides for the whole cluster; the one that creates it
    emits ``campaign.started``.  It is the first thing `run_one` does, so the
    alert comes when Slurm gives the campaign a node, not when a task ends,
    and a task that then halts on a changed dependency has still started the
    campaign: ``campaign.halted`` follows, which is what happened.  A task put
    back to ``pending`` and run again finds the file, and so does a campaign
    extended later: it started once.  Never raises: alerting must not fail a
    run that is about to happen.
    """
    import socket

    from scut import tally

    tasks_path = Path(ref["tasks_path"])
    try:
        if tally.claim(tasks_path.parent / "started"):
            alerts.campaign_started(
                tasks_path,
                alerts.CampaignStarted(
                    array_job_id=os.environ.get("SLURM_ARRAY_JOB_ID") or None,
                    position=ref["position"],
                    total=ref["total"],
                    host=socket.gethostname(),
                ),
            )
    except Exception as e:  # the run goes on; only the report of its start is lost
        logger.warning(f"could not report the start of {tasks_path}: {e!r}")


def report_end(ref: TaskRef, run_dir: str, code: int) -> None:
    """Take this run's tickets (`scut.tally`); the last of an array or campaign alerts.

    Under ``<version_dir>/finished/``: ``arrays/<array job id>/`` has one
    ticket per task of this array, ``tasks/<position>`` marks a task that has
    finished at least once, and ``campaign/`` has one ticket per task's first
    finish, so a task that runs again is not counted twice.  Never raises:
    alerting must not fail a run that has already happened.
    """
    import socket

    from scut import tally

    tasks_path = Path(ref["tasks_path"])
    finished = tasks_path.parent / "finished"
    run = tally.FinishedRun(
        position=ref["position"], exit_code=code, host=socket.gethostname(), run_dir=run_dir
    )
    try:
        array_id = os.environ.get("SLURM_ARRAY_JOB_ID")
        size = int(os.environ.get("SLURM_ARRAY_TASK_COUNT") or 0)
        if array_id and size:
            arrays = finished / "arrays" / array_id
            if tally.take_ticket(arrays, run) == size:
                runs = tally.read_tickets(arrays, size)
                alerts.array_finished(tasks_path, array_id, runs, ref["total"])
        first_finish = tally.claim(finished / "tasks" / str(ref["position"]))
        if first_finish and tally.take_ticket(finished / "campaign", run) == ref["total"]:
            _campaign_finished_here(tasks_path)
    except Exception as e:  # the run's result is safe; only the report of it is lost
        logger.warning(f"could not report the end of {run_dir}: {e!r}")


def _campaign_finished_here(tasks_path: Path) -> None:
    """The last task's view of the campaign: settled in memory from the runs'
    ``outcome.json``, as ``scut submit`` would, but never written back (only
    ``submit`` holds the lock).  Emits the same alert ``submit`` would, so the
    two converge on one."""
    data: TasksFile = json.loads(tasks_path.read_text())
    reconcile(data)
    alerts.campaign_finished(data, tasks_path)


def cancel_stale_postprocess(data: TasksFile, tasks_path: Path) -> None:
    """Cancel the newest hook if it has not ended, because work is coming that
    it must not be taken for the end of.

    Marked cancelled in ``tasks.json`` *before* ``scancel``: a hook that is
    already running is told SIGTERM, ends ``failed`` (signal 15), and must see
    on the node that it was meant to, or it would send a failure alert for what
    was asked.  ``scancel`` of a job that has just ended is an error that
    changes nothing, so its exit code is not looked at.
    """
    run = postprocess.supersede(data, tasks_path)
    if run is None:
        return
    persist(data, tasks_path)
    job = run["job_id"]
    logger.info(
        f"cancelling postprocess generation {run['generation']} (job {job}): "
        f"the campaign has work again, and a new hook will be queued after it"
    )
    if job is None:  # a local run's: nothing in Slurm to cancel
        return
    try:
        subprocess.run(["scancel", job], capture_output=True, check=False)
    except FileNotFoundError:
        raise ScutError("scancel not found; please check your Slurm configuration") from None


def hook_spec(data: TasksFile, slurm_cfg: SlurmSpec, limits: ResourceLimits) -> SlurmSpec:
    """Where the postprocess job goes: ``[postprocess] partition``, else the
    campaign's.

    A GPU campaign has to say: a job that asks for no GPU is accepted on a GPU
    partition (DelftBlue, 2026-12-30) and gets none, so by default every such
    campaign would end with a job idling a GPU node, which HPC staff notice.
    Which partition has only CPUs is a site's matter, so scut does not guess.
    The campaign's own GPU partition may be named again, for a command that
    computes on a GPU, and then it must ask for one.
    """
    table = data["postprocess"]
    partition = table.get("partition")
    if limits.gpus and partition is None:
        raise Refusal(
            "this campaign requests GPUs, and [postprocess] names no partition for the "
            "job that runs at the end",
            'add [postprocess] partition with a CPU partition of your cluster (e.g. "compute-p2" '
            "on DelftBlue). If your [postprocess] command itself computes on a GPU, you may "
            f'name the GPU partition again ("{slurm_cfg.partition}"), and must then also set '
            "[postprocess] gpus; then run `scut build` again",
        )
    if limits.gpus and partition == slurm_cfg.partition and not table.get("gpus"):
        raise Refusal(
            f"[postprocess] partition is the campaign's GPU partition, {partition}, and the job "
            f"asks for no GPU: it would sit on a GPU node without using one",
            "set [postprocess] gpus if the command computes on a GPU; otherwise name a CPU "
            "partition; then run `scut build` again",
        )
    if partition is None or partition == slurm_cfg.partition:
        return slurm_cfg
    # The campaign's node features need not exist in another partition.
    return replace(slurm_cfg, partition=partition, constraint=None)


def attach_postprocess(
    data: TasksFile, tasks_path: Path, slurm_cfg: SlurmSpec, limits: ResourceLimits
) -> None:
    """Queue the hook, to start when the arrays still live have ended (at once
    if there are none), and record it.

    Like an array (`_submit_batch`), nothing may stop scut from sbatch until
    the record is written.  If it cannot be, the job is queued all the same, so
    the error says which, and what to do.
    """
    # Only arrays still in the queue: Slurm's documentation says what ``afterany``
    # waits for, and nothing of a job it has already forgotten, which a task
    # whose wrapper was killed (so still ``submitted``) may name.
    queued = queued_array_ids()
    after = [a for a in postprocess.live_arrays(data) if a in queued]
    extra = {"dependency": "afterany:" + ":".join(after)} if after else None
    hook = postprocess.resources(data["postprocess"], limits, len(data["tasks"]))
    spec = hook_spec(data, slurm_cfg, limits)
    if spec.partition != slurm_cfg.partition:
        # For its warnings: the other partition has limits of its own.
        get_submit_quota(spec, hook.time_limit_minutes)
    executor = _executor(tasks_path, spec, hook, extra)
    executor.update_parameters(
        name=f"{slurm_cfg.experiment_name}-v{tasks_path.parent.name}:postprocess"
    )
    with signals_deferred():
        generation = postprocess.begin(data, tasks_path)
        job = executor.submit(
            run_postprocess,
            postprocess.wrapper_argv(data, tasks_path, generation),
            str(postprocess.generation_dir(tasks_path, generation)),
            str(tasks_path.resolve()),
            generation,
        )
        job_id = str(job.job_id)
        postprocess.record(data, generation, job_id=job_id, after=after)
        try:
            persist(data, tasks_path)
        except OSError as e:
            raise ScutError(
                f"sbatch accepted the postprocess hook (job {job_id}), but {tasks_path} "
                f"could not be written ({e}): free space, `scancel {job_id}`, and submit again"
            ) from e
    waits = f"after array(s) {', '.join(after)}" if after else "now: nothing is left to wait for"
    logger.success(f"queued the postprocess hook, generation {generation} (job {job_id}), {waits}")


def _wait_until_settled(data: TasksFile, outcomes: dict[str, Found]) -> int:
    """How many tasks have no outcome, once `SETTLE_TRIES` looks have been taken
    (fewer if every task has one sooner).  Each look reads only the outcomes
    still missing, into `outcomes`; `data` is settled in memory, not written."""
    left = 0
    for attempt in range(SETTLE_TRIES):
        postprocess.read_missing(data, outcomes)
        left = postprocess.unsettled(data, outcomes)
        if left == 0 or attempt == SETTLE_TRIES - 1:
            break
        time.sleep(SETTLE_PAUSE)
    return left


def _write_summary(
    tasks: Path, data: TasksFile, outcomes: dict[str, Found], generation: int
) -> None:
    """The generation's ``summary.json``, if the config wants one.  Never raises:
    the command runs whether or not the summary could be written."""
    if not data["postprocess"]["summary"]:
        return
    try:
        path = postprocess.write_summary(tasks, postprocess.summarize(data, outcomes, generation))
        logger.info(f"wrote {path}")
    except Exception as e:  # the summary is a convenience; the command is what was asked
        logger.warning(f"could not write the summary of generation {generation}: {e!r}")


def _was_cancelled(tasks_path: Path, generation: int) -> bool:
    """Whether ``scut submit`` cancelled this generation (`cancel_stale_postprocess`)."""
    try:
        data: TasksFile = json.loads(tasks_path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return any(
        r["generation"] == generation and r.get("cancelled")
        for r in data.get("postprocess_runs", [])
    )


def run_postprocess(argv: list[str], run_dir: str, tasks_path: str, generation: int) -> int:
    """Executed on the compute node, for the hook's job.  Picklable, like `run_one`.

    Reads every started task's outcome and writes the summary, then starts the
    hook's command (`argv`, empty when there is none) through the wrapper,
    unless the campaign was halted or cancelled (see `scut.postprocess`);
    either way ``outcome.json`` in `run_dir` says what happened.  Plain values
    only, as in `run_one`.  A command that fails raises `RunFailedError`, so
    Slurm says ``FAILED``.

    Never touches ``tasks.json``, which only ``scut submit`` writes under its
    lock.  On success the hook's ``postprocess/latest`` is pointed at it, and
    for a command the alert is sent from here, with the result already in place.
    """
    signal.signal(signal.SIGUSR2, _ignore_signal)  # as in `run_one`
    tasks, directory = Path(tasks_path), Path(run_dir)
    data: TasksFile = json.loads(tasks.read_text())
    outcomes: dict[str, Found] = {}
    halted = halt.path(tasks).exists()
    if halted:
        postprocess.read_missing(data, outcomes)  # once: a halted campaign is not waited on
        left = 0
    else:
        left = _wait_until_settled(data, outcomes)
    # Before the command, so that what it finds is on disk (and ``scut status``
    # shows it) however long the command runs or however it ends.  Not for a
    # halted campaign: that is not an end to take stock at.
    steps = None if halted else _check_steps(tasks, data, generation)
    _write_summary(tasks, data, outcomes, generation)
    if not argv:
        write_summary_only_outcome(directory)
        postprocess.repoint_latest(tasks, generation)
        # A hook with no command has nothing to say of its own: it speaks only
        # if it noticed something in the campaign.
        if steps is not None and steps.oom and not _was_cancelled(tasks, generation):
            _report_postprocess(
                tasks, generation, directory, 0, read_outcome(directory), steps=steps
            )
        return 0
    if halted:
        write_skipped_outcome(directory, "the campaign is halted")
        return 0
    if left:
        write_skipped_outcome(
            directory,
            f"{left} task(s) have no outcome: the campaign was cancelled, or is not finished",
        )
        return 0
    code = _run_wrapper(argv, run_dir)
    outcome = read_outcome(directory)
    if code == HALT_EXIT and halt.halted_outcome(outcome):
        return code
    if not _was_cancelled(tasks, generation):
        _report_postprocess(tasks, generation, directory, code, outcome, steps=steps)
    if code != 0:
        raise RunFailedError(code)
    return code


def _check_steps(tasks: Path, data: TasksFile, generation: int) -> slurm_steps.StepsReport | None:
    """What Slurm says of the steps of the tasks that exited 0 (`scut.slurm_steps`),
    written to the generation's directory.  None if it could not be done: it never
    raises, as the summary and the command are what the hook was asked for."""
    try:
        report = slurm_steps.check(data, tasks, generation)
        slurm_steps.write(tasks, report)
    except Exception as e:
        logger.warning(f"could not check the job steps of generation {generation}: {e!r}")
        return None
    if not report.ok:
        logger.warning(
            f"the job steps of {report.checked} done tasks were not read: {report.sacct}"
        )
    for t in report.oom:
        logger.warning(
            f"task {t.position} exited 0, but Slurm ended its job's step(s) {t.slurm_step_states}"
        )
    return report


def _report_postprocess(
    tasks: Path,
    generation: int,
    directory: Path,
    code: int,
    outcome: dict[str, Any] | None,
    *,
    steps: slurm_steps.StepsReport | None,
) -> None:
    """The result of a hook that ran: ``latest`` if it succeeded, and its alert, with
    what `steps` found.  Never raises: the hook's result is safe, only the report
    of it would be lost."""
    try:
        # A wrapper that was killed outright leaves no outcome: the exit code stands in.
        ended = outcome or {"exit_code": code, "signal": None}
        if code == 0:
            postprocess.repoint_latest(tasks, generation)
        oom = [
            alerts.OomRun(t.position, t.slurm_job_id, t.oom_kill_events)
            for t in (steps.oom if steps is not None else [])
        ]
        alerts.postprocess_ended(tasks, generation, ended, directory, oom)
    except Exception as e:
        logger.warning(f"could not report the end of postprocess generation {generation}: {e!r}")


def array_name(experiment_name: str, tasks_path: Path, first: int, last: int, total: int) -> str:
    """``<experiment>-v<version>:<first>-<last>/<total>``, 1-based task positions.

    Slurm's mail for an array carries its name as given at submission (a
    rename while it runs does not reach the mail; #10, E2), so the name is what
    says which campaign, and which part of it, a mail is about.  It avoids
    characters that sbatch would need quoted (``#``, spaces).
    """
    return f"{experiment_name}-v{tasks_path.parent.name}:{first}-{last}/{total}"


def mail_parameters(tasks_path: Path) -> dict[str, str]:
    """sbatch's mail options from ``[slurm] mail`` in the user's alerts.toml;
    none for a muted campaign (`alerts.mute`).

    Decided per submission: Slurm keeps the mail type an array was submitted
    with, so muting or unmuting later changes the arrays submitted after it.
    """
    if alerts.is_muted(tasks_path):
        return {}
    from scut.alerts import settings

    cfg = settings.load()
    if cfg is None or cfg.slurm_mail is None:
        return {}
    return {"mail-type": settings.SLURM_MAIL_TYPES[cfg.slurm_mail]}


def submit(tasks_path: Path, *, limit: int | None = None, rerun_postprocess: bool = False) -> int:
    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by a running local scut run; not submitting")
            return LOCKED
        return _submit(tasks_path, limit=limit, rerun_postprocess=rerun_postprocess)


def _submit_batch(
    executor: Any,
    data: TasksFile,
    tasks_path: Path,
    chunk: list[Task],
    *,
    name: str,
    after: list[str],
    run_one_args: Callable[[Task], tuple[Any, ...]],
) -> str:
    """One ``sbatch --array`` of `chunk`, then its record in ``tasks.json``.
    -> the array's id.  It starts once the arrays in `after` have ended.

    From sbatch until the record is written, nothing may stop scut: the array
    is queued either way, and a lost record means submitting its tasks again
    (see the module docstring)."""
    if after:
        executor.update_parameters(slurm_dependency="afterany:" + ":".join(after))
    with signals_deferred():
        with executor.batch():
            jobs = [executor.submit(run_one, *run_one_args(t)) for t in chunk]
        job_ids = {t["id"]: str(job.job_id) for t, job in zip(chunk, jobs, strict=True)}
        for t in chunk:
            t["status"], t["slurm_job_id"] = "submitted", job_ids[t["id"]]
            logger.debug(f"{t['id']} -> job {job_ids[t['id']]}")
        batch = UnrecordedBatch(
            array=job_ids[chunk[0]["id"]].partition("_")[0],
            name=name,
            at=clock.iso(clock.now()),
            jobs=job_ids,
        )
        record_batch(data, tasks_path, batch)
    return batch.array


def _executor(
    tasks_path: Path,
    slurm_cfg: SlurmSpec,
    limits: ResourceLimits,
    extra: dict[str, str] | None = None,
) -> Any:
    """A submitit executor carrying the campaign's sbatch options; each of
    its batches is one ``sbatch --array``.  `extra` adds sbatch options of
    its own (the hook's ``dependency``)."""
    import submitit

    executor = submitit.AutoExecutor(folder=str(tasks_path.parent / "slurmlogs"))
    # Only when set: a campaign without them gets the sbatch it always did,
    # and one without an account is charged to the user's default.
    if slurm_cfg.constraint is not None:
        executor.update_parameters(slurm_constraint=slurm_cfg.constraint)
    if slurm_cfg.qos is not None:
        executor.update_parameters(slurm_qos=slurm_cfg.qos)
    if slurm_cfg.account is not None:
        executor.update_parameters(slurm_account=slurm_cfg.account)
    # --gpus-per-task, not --gres or --gpus: DelftBlue rejects both.
    if limits.gpus:
        executor.update_parameters(slurm_gpus_per_task=limits.gpus)
    # The `%N` of `--array`.
    if slurm_cfg.max_running is not None:
        executor.update_parameters(slurm_array_parallelism=slurm_cfg.max_running)
    executor.update_parameters(
        slurm_partition=slurm_cfg.partition,
        timeout_min=limits.time_limit_minutes,
        cpus_per_task=limits.cpus,
        slurm_setup=BATCH_SETUP,
        slurm_additional_parameters={
            "mem-per-cpu": str(limits.mem_per_cpu),
            "ntasks": 1,
            "signal": TIME_LIMIT_SIGNAL,
            **mail_parameters(tasks_path),
            **(extra or {}),
        },
    )
    # No name here: each array is named after its range of tasks (`array_name`).
    return executor


def _arrays_to_wait_for(data: TasksFile, slurm_cfg: SlurmSpec) -> list[str]:
    """What the first array of this submit waits for: under ``max_running``,
    the campaign's arrays still in the queue, since ``%N`` holds within one
    array only; without a cap, nothing."""
    if slurm_cfg.max_running is None:
        return []
    logger.info(
        f"at most {slurm_cfg.max_running} tasks run at once ([slurm] max_running; "
        f"{GPU_MAX_RUNNING} for a GPU campaign that sets none)"
    )
    live = postprocess.live_arrays(data)
    if not live:
        return []
    queued = queued_array_ids()
    return [a for a in live if a in queued]


def _quota_budget(slurm_cfg: SlurmSpec, limits: ResourceLimits) -> tuple[int, int]:
    """-> (jobs of ours queued or running, how many more may be submitted)."""
    quota = get_submit_quota(slurm_cfg, limits.time_limit_minutes)
    if quota is None:
        logger.warning(f"MaxSubmitJobsPU not found — using fallback of {FALLBACK_QUOTA}")
        quota = FALLBACK_QUOTA
    queued = current_submitted_count()
    return queued, max(0, quota - queued)


def _submit(  # noqa: PLR0915 -- one submission, top to bottom; the hook adds its steps to it
    tasks_path: Path, *, limit: int | None = None, rerun_postprocess: bool = False
) -> int:
    abort.check(tasks_path)
    data: TasksFile = json.loads(tasks_path.read_text())
    tasks = data["tasks"]
    wrapper: WrapperInvocation = {
        "wrapper_python": data["wrapper_python"],
        "wrapper_path": data["wrapper_path"],
    }
    hooked = postprocess.is_declared(data)
    if rerun_postprocess and not hooked:
        raise Refusal(
            f"{tasks_path} runs nothing at the end (no summary, no command), "
            f"so there is nothing to run again",
            "build a new campaign from a config that does not turn the summary off "
            "(docs/postprocess.rst)",
        )

    # First, arrays an interrupted submit queued but could not record.
    settle_unrecorded(data, tasks_path)
    # Tasks whose wrapper has finished leave `submitted` here, from their
    # outcome.json.  (One whose wrapper was SIGKILLed has none, and stays.)
    if reconcile(data):
        persist(data, tasks_path)
    alerts.campaign_finished(data, tasks_path)
    if rerun_postprocess:
        data["postprocess_due"] = True

    remaining = pending_tasks(data, limit)
    if not remaining:
        if hooked and postprocess.is_due(data):
            slurm_cfg, limits = slurm_spec(data, tasks_path)
            _, budget = _quota_budget(slurm_cfg, limits)
            _attach_if_room(data, tasks_path, slurm_cfg, limits, budget)
        else:
            logger.info("nothing submitted this run (no pending tasks)")
        return 0
    check_wrapper_python(data, remaining)
    halt.check(data, tasks_path)
    slurm_cfg, limits = slurm_spec(data, tasks_path)
    if hooked:
        # Work is about to be submitted, so a hook that has not ended would
        # report on an unfinished campaign: cancel it, and queue a new one
        # after this work.
        hook_spec(data, slurm_cfg, limits)  # refused before any task is queued
        cancel_stale_postprocess(data, tasks_path)
        data["postprocess_due"] = True

    queued, budget = _quota_budget(slurm_cfg, limits)
    # One slot is kept for the hook, which is attached once nothing is pending.
    task_budget = max(0, budget - (1 if hooked else 0))
    cap = array_cap(slurm_cfg)
    log = logger.debug if cap.set_by == "scut's default" else logger.info
    log(f"arrays of at most {cap.value} tasks ({cap.set_by})")

    # Older tasks.json files predate the field and get 1 (no alignment).
    group = max(1, int(data.get("variants_per_instance", 1)))
    logger.debug(
        f"pending={len(remaining)} queued/running={queued} "
        f"budget={budget} array-size={cap.value} block={group}"
    )

    submitted = 0
    if task_budget == 0:
        logger.info("nothing submitted this run (no quota headroom)")
    else:
        executor = _executor(tasks_path, slurm_cfg, limits)
        position = {t["id"]: i for i, t in enumerate(tasks, 1)}

        checks = halt.node_checks(data, tasks_path)
        scut_sha256 = halt.scut_fingerprint()
        campaign = str(tasks_path.resolve())
        after = _arrays_to_wait_for(data, slurm_cfg)
        while remaining and task_budget > 0:
            batch_size = min(cap.value, task_budget, len(remaining))
            if batch_size < len(remaining):
                # Only a partial batch can split a block; the final batch takes
                # the rest.  If headroom is too small for even one whole block,
                # submit unaligned rather than stalling on a budget that will
                # never fit.
                batch_size = (batch_size // group) * group or min(task_budget, len(remaining))
            chunk, remaining = remaining[:batch_size], remaining[batch_size:]

            name = array_name(
                slurm_cfg.experiment_name,
                tasks_path,
                position[chunk[0]["id"]],
                position[chunk[-1]["id"]],
                len(tasks),
            )
            executor.update_parameters(name=name)
            array = _submit_batch(
                executor,
                data,
                tasks_path,
                chunk,
                name=name,
                after=after,
                run_one_args=lambda t: (
                    task_argv(t, wrapper, checks),
                    t["run_dir"],
                    TaskRef(
                        tasks_path=campaign,
                        task_id=t["id"],
                        position=position[t["id"]],
                        total=len(tasks),
                    ),
                    scut_sha256,
                ),
            )
            after = [array] if slurm_cfg.max_running is not None else []
            task_budget -= batch_size
            submitted += batch_size
            logger.info(
                f"submitted batch of {batch_size} (budget remaining: {task_budget}, "
                f"pending remaining: {len(remaining)})"
            )

    if hooked and postprocess.is_due(data) and not any(t["status"] == "pending" for t in tasks):
        _attach_if_room(data, tasks_path, slurm_cfg, limits, budget - submitted)
    n_pending = sum(1 for t in tasks if t["status"] == "pending")
    n_submitted = sum(1 for t in tasks if t["status"] == "submitted")
    logger.success(f"still-pending={n_pending}  total-submitted-so-far={n_submitted}")
    return 0


def _attach_if_room(
    data: TasksFile, tasks_path: Path, slurm_cfg: SlurmSpec, limits: ResourceLimits, budget: int
) -> None:
    """Attach the hook if one more job fits in the quota; otherwise say that the
    next ``scut submit`` will."""
    hook_spec(data, slurm_cfg, limits)  # refused before anything is cancelled
    if budget < 1:
        logger.warning(
            "no quota headroom to queue the postprocess hook: run `scut submit` again "
            "once some of the queue has drained"
        )
        persist(data, tasks_path)  # the flag set above, which makes that submit attach it
        return
    cancel_stale_postprocess(data, tasks_path)  # for `--postprocess`: one hook at a time
    attach_postprocess(data, tasks_path, slurm_cfg, limits)
