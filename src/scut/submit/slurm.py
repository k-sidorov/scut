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
* **The quota is read, not assumed.**  Submitting past ``MaxSubmitPU`` fails the
  whole ``sbatch``, so ``scut submit`` is designed to be run repeatedly: each
  run drains as much of the backlog as the quota allows.  It is the limit of
  the QOS the jobs will run under (``[slurm].qos``, else the association's
  default), falling back to the first QOS that sets one, which is all scut
  did before a site with several QOS per user showed it to be a guess.
"""

from __future__ import annotations

import getpass
import json
import subprocess
from dataclasses import MISSING, dataclass, fields
from pathlib import Path

from loguru import logger

from scut import alerts, halt
from scut.config import Refusal, ScutError
from scut.model import ResourceLimits, SlurmSpec, TasksFile, WrapperInvocation
from scut.products import read_outcome, reconcile
from scut.tasks import task_argv
from scut.wrap import HALT_EXIT

from .common import LOCKED, check_wrapper_python, pending_tasks, persist, start_one, task_lock

CHUNK = 1000  # per-sbatch-array cap (MaxArraySize), not a per-run cap
FALLBACK_QUOTA = 500


#: Why a quota came from the first QOS row: the old rule, kept as the fallback.
FIRST_QOS = "the first QOS that sets one"


@dataclass(frozen=True)
class SubmitQuota:
    """A ``MaxSubmitPU``, the QOS it was read from, and why that QOS
    (`scut doctor` shows all three)."""

    #: The QOS whose row held the value.
    qos: str
    #: Its ``MaxSubmitPU``: how many jobs of ours may be queued or running at once.
    max_submit: int
    #: Why this QOS: ``[slurm].qos``, ``your default QOS``, ...
    how: str = FIRST_QOS


#: ``sacctmgr``'s query for the quota; one row per QOS, ``name|MaxSubmitPU``.
QOS_QUERY = ["sacctmgr", "show", "qos", "format=Name,MaxSubmitPU", "--parsable2", "--noheader"]


def assoc_query(user: str) -> list[str]:
    """``sacctmgr``'s query for `user`'s associations: ``account|qos,qos|default``."""
    return [
        "sacctmgr",
        "show",
        "assoc",
        f"user={user}",
        "format=Account,QOS,DefaultQOS",
        "--parsable2",
        "--noheader",
    ]


@dataclass(frozen=True)
class ApplicableQos:
    """The QOS a job of ours will run under, as far as scut can tell."""

    name: str
    #: Why scut thinks so; becomes `SubmitQuota.how`.
    how: str


def applicable_qos(assoc_stdout: str, account: str | None, qos: str | None) -> ApplicableQos | None:
    """The QOS sbatch will use: `qos` if the config names one, else the
    association's default QOS, else the only QOS it allows; None if unclear.

    Rows of `account` are preferred, since that is what the job is charged
    to; a user with one association needs no account to be named.
    """
    if qos:
        return ApplicableQos(qos, "[slurm].qos")
    rows = []
    for line in assoc_stdout.splitlines():
        if line.strip():
            cells = [c.strip() for c in line.split("|")]
            rows.append([*cells, "", "", ""][:3])  # account, qos list, default qos
    rows = [r for r in rows if r[0] == account] or rows
    defaults = {r[2] for r in rows if r[2]}
    if len(defaults) == 1:
        return ApplicableQos(defaults.pop(), "your default QOS")
    allowed = {q for r in rows for q in r[1].split(",") if q}
    if len(allowed) == 1:
        return ApplicableQos(allowed.pop(), "the only QOS you may use")
    return None


def choose_submit_quota(qos_stdout: str, applicable: ApplicableQos | None) -> SubmitQuota | None:
    """``MaxSubmitPU`` of the `applicable` QOS, from `QOS_QUERY`'s output.

    When it is unknown or sets none, the first QOS row that sets one: the
    rule scut always had, which matches what is observed on DelftBlue but
    can pick the wrong QOS on a site with several (Monash M3 gives each user
    about six).  Falling back to it, rather than to `FALLBACK_QUOTA`, keeps
    every site where the new rule finds nothing exactly as it was.
    """
    rows = [line.strip().partition("|") for line in qos_stdout.splitlines()]
    values = {name: value for name, _, value in rows if value.strip().isdigit()}
    if applicable and applicable.name in values:
        return SubmitQuota(applicable.name, int(values[applicable.name]), applicable.how)
    if not values:
        return None
    first = next(iter(values))  # dicts keep sacctmgr's row order
    return SubmitQuota(first, int(values[first]))


def _sacctmgr(argv: list[str]) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise ScutError("sacctmgr not found; please check your Slurm configuration") from None
    if r.returncode != 0:
        logger.debug(f"{' '.join(argv)} exited {r.returncode}: {r.stderr.strip()}")
    return r.stdout


def read_submit_quota(spec: SlurmSpec) -> SubmitQuota | None:
    """The quota for a submission under `spec`; see `choose_submit_quota`."""
    applicable = applicable_qos(_sacctmgr(assoc_query(getpass.getuser())), spec.account, spec.qos)
    return choose_submit_quota(_sacctmgr(QOS_QUERY), applicable)


def get_submit_quota(spec: SlurmSpec) -> int | None:
    """``MaxSubmitPU`` for `spec`'s jobs; None if no QOS sets one."""
    quota = read_submit_quota(spec)
    if quota:
        logger.debug(f"MaxSubmitPU {quota.max_submit} from QOS {quota.qos} ({quota.how})")
    return quota.max_submit if quota else None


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


def slurm_spec(data: TasksFile, tasks_path: Path) -> tuple[SlurmSpec, ResourceLimits]:
    """``[slurm]`` and ``[resource_limits]`` as recorded in `data`, checked.

    Checked here, not at build: a campaign that only ever runs locally needs
    neither table filled in.  Keys are checked for presence only; the values
    go to submitit as they were written, as they always have.
    """
    where = data.get("source_config", str(tasks_path))
    slurm, limits = data["slurm"], data["resource_limits"]
    required = [f for f in fields(SlurmSpec) if f.default is MISSING]
    missing = [f"[slurm].{f.name}" for f in required if f.name not in slurm] + [
        f"[resource_limits].{f.name}" for f in fields(ResourceLimits) if f.name not in limits
    ]
    if missing:
        raise Refusal(
            f"{tasks_path} cannot be submitted to Slurm: {where} has no {', '.join(missing)}",
            f"add {'them' if len(missing) > 1 else 'it'} to {where} and run `scut build` again",
        )
    # Optional, and newer than most campaigns.  A non-string would reach sbatch
    # as Python's repr of it, so it is refused rather than passed on.
    optional = {key: slurm.get(key) for key in ("constraint", "qos")}
    for key, value in optional.items():
        if value is not None and not isinstance(value, str):
            raise Refusal(
                f"{where}: [slurm].{key} must be a string, as sbatch takes it",
                f'e.g. {key} = "{"amd" if key == "constraint" else "normal"}", '
                f"then run `scut build` again",
            )
    return (
        SlurmSpec(
            experiment_name=slurm["experiment_name"],
            partition=slurm["partition"],
            account=slurm["account"],
            constraint=slurm.get("constraint"),
            qos=slurm.get("qos"),
        ),
        ResourceLimits(
            time_limit_minutes=limits["time_limit_minutes"],
            cpus=limits["cpus"],
            mem_per_cpu=limits["mem_per_cpu"],
        ),
    )


class CampaignHaltedError(Exception):
    """Raised by `run_one` for a halted run, so that Slurm records the task
    ``FAILED`` rather than ``COMPLETED``; the next ``scut submit`` puts it back
    to ``pending`` from its ``outcome.json``."""


def run_one(
    argv: list[str],
    run_dir: str,
    scut_sha256: str | None = None,
    tasks_path: str | None = None,
    task_id: str | None = None,
) -> int:
    """Executed on the compute node.  Must stay picklable and dependency-light.

    First, the scut the node imported must be the one that submitted
    (`halt.scut_fingerprint`); otherwise the campaign halts and the wrapper is
    not started.  The extra arguments are plain strings, not a dataclass: a
    class would have to exist under the same name in whatever scut the node
    imports, days later, for the job to unpickle at all.  A job queued by an
    older scut passes none of them, and is not checked.
    """
    tasks = Path(tasks_path) if tasks_path is not None else None
    if tasks is not None and scut_sha256 is not None:
        found = halt.scut_fingerprint()
        if found != scut_sha256:
            halt.halt_for_scut(tasks, scut_sha256, found, task_id=task_id, run_dir=run_dir)
            _alert_halt(tasks, run_dir)
            raise CampaignHaltedError(f"scut changed since this task was submitted: {tasks}")
    code = start_one(argv, run_dir).wait()
    if tasks is not None and code == HALT_EXIT and halt.halted_outcome(read_outcome(run_dir)):
        _alert_halt(tasks, run_dir)
        raise CampaignHaltedError(f"the campaign is halted: {halt.path(tasks)}")
    return code


def _alert_halt(tasks_path: Path, run_dir: str) -> None:
    """``campaign.halted``, from the run that halted the campaign.  The rest of a
    draining array leave it be: it exists, and the store is on a shared disk."""
    record = halt.read(tasks_path)
    if record is not None and record.run_dir == Path(run_dir):
        alerts.campaign_halted(tasks_path, record)


def submit(tasks_path: Path, *, limit: int | None = None) -> int:
    with task_lock(tasks_path) as held:
        if not held:
            logger.error(f"{tasks_path} is locked by a running local scut run; not submitting")
            return LOCKED
        return _submit(tasks_path, limit=limit)


def _submit(tasks_path: Path, *, limit: int | None = None) -> int:
    data: TasksFile = json.loads(tasks_path.read_text())
    tasks = data["tasks"]
    wrapper: WrapperInvocation = {
        "wrapper_python": data["wrapper_python"],
        "wrapper_path": data["wrapper_path"],
    }

    # Tasks whose wrapper has finished leave `submitted` here, from their
    # outcome.json.  (One whose wrapper was SIGKILLed has none, and stays.)
    if reconcile(data):
        persist(data, tasks_path)
    alerts.campaign_finished(data, tasks_path)

    remaining = pending_tasks(data, limit)
    if not remaining:
        logger.info("nothing submitted this run (no pending tasks)")
        return 0
    check_wrapper_python(data, remaining)
    halt.check(data, tasks_path)
    slurm_cfg, limits = slurm_spec(data, tasks_path)

    quota = get_submit_quota(slurm_cfg)
    if quota is None:
        logger.warning(f"MaxSubmitJobsPU not found — using fallback of {FALLBACK_QUOTA}")
        quota = FALLBACK_QUOTA
    queued = current_submitted_count()
    budget = max(0, quota - queued)

    # Older tasks.json files predate the field and get 1 (no alignment).
    group = max(1, int(data.get("variants_per_instance", 1)))
    logger.debug(
        f"pending={len(remaining)} queued/running={queued} "
        f"budget={budget} chunk-cap={CHUNK} block={group}"
    )

    if budget == 0:
        logger.info("nothing submitted this run (no quota headroom)")
    else:
        import submitit

        executor = submitit.AutoExecutor(folder=str(tasks_path.parent / "slurmlogs"))
        # Only when set, so a campaign without them gets the sbatch it always did.
        if slurm_cfg.constraint is not None:
            executor.update_parameters(slurm_constraint=slurm_cfg.constraint)
        if slurm_cfg.qos is not None:
            executor.update_parameters(slurm_qos=slurm_cfg.qos)
        executor.update_parameters(
            slurm_partition=slurm_cfg.partition,
            slurm_account=slurm_cfg.account,
            timeout_min=limits.time_limit_minutes,
            cpus_per_task=limits.cpus,
            slurm_additional_parameters={"mem-per-cpu": str(limits.mem_per_cpu), "ntasks": 1},
            name=slurm_cfg.experiment_name,
        )

        checks = halt.node_checks(data, tasks_path)
        scut_sha256 = halt.scut_fingerprint()
        campaign = str(tasks_path.resolve())
        submitted = 0
        while remaining and budget > 0:
            batch_size = min(CHUNK, budget, len(remaining))
            if batch_size < len(remaining):
                # Only a partial batch can split a block; the final batch takes
                # the rest.  If headroom is too small for even one whole block,
                # submit unaligned rather than stalling on a budget that will
                # never fit.
                batch_size = (batch_size // group) * group or min(budget, len(remaining))
            chunk, remaining = remaining[:batch_size], remaining[batch_size:]

            with executor.batch():
                jobs = [
                    executor.submit(
                        run_one,
                        task_argv(t, wrapper, checks),
                        t["run_dir"],
                        scut_sha256,
                        campaign,
                        t["id"],
                    )
                    for t in chunk
                ]
            for t, job in zip(chunk, jobs, strict=True):
                t["status"], t["slurm_job_id"] = "submitted", job.job_id
                logger.debug(f"{t['id']} -> job {job.job_id}")

            persist(data, tasks_path)
            budget -= batch_size
            submitted += batch_size
            logger.info(
                f"submitted batch of {batch_size} (budget remaining: {budget}, "
                f"pending remaining: {len(remaining)})"
            )

    n_pending = sum(1 for t in tasks if t["status"] == "pending")
    n_submitted = sum(1 for t in tasks if t["status"] == "submitted")
    logger.success(f"still-pending={n_pending}  total-submitted-so-far={n_submitted}")
    return 0
