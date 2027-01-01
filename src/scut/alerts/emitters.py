"""The alerts scut emits, built in one place so every emitter builds the same key."""

from __future__ import annotations

import json
import socket
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from scut import clock
from scut.model import TasksFile

from . import delivery, store
from .details import (
    ArrayFinished,
    CampaignFinished,
    CampaignHalted,
    CampaignRef,
    CampaignStarted,
    Detail,
    FailedRun,
    OomRun,
    PostprocessEnded,
    ScheduleEnded,
    WrapperUnstarted,
)
from .kinds import CATALOGUE, Severity
from .mute import is_muted
from .record import Alert

if TYPE_CHECKING:
    from scut.model import HaltRecord
    from scut.tally import FinishedRun

#: How many failed runs an ``array.finished`` names; the rest are counted.
ARRAY_FAILED_DIRS = 20
#: How many tasks with OOM'd steps a postprocess alert lists; it counts the rest.
OOM_LISTED = 20


def campaign_ref(tasks_path: Path, data: TasksFile | None = None) -> CampaignRef:
    """The campaign of `tasks_path`, for an alert's subject and record."""
    if data is None:
        data = json.loads(tasks_path.read_text())
    return CampaignRef(
        tasks_path=str(tasks_path),
        experiment_name=data["slurm"].get("experiment_name") or tasks_path.parent.parent.name,
        version=tasks_path.parent.name,
    )


def emit(
    kind: str,
    *,
    key: str,
    detail: Detail | None = None,
    campaign: CampaignRef | None = None,
    severity: Severity | None = None,
) -> Alert | None:
    """Record an alert, unless one with this `key` exists, and push it unless
    its campaign is muted (`mute`).

    -> the new alert, or None if it already existed or could not be written.
    """
    if kind not in CATALOGUE:
        raise ValueError(f"{kind!r} is not in alerts.CATALOGUE")
    parse = CATALOGUE[kind].parse
    if detail is not None and type(detail) is not type(parse({})):
        expected = type(parse({})).__name__
        raise TypeError(f"{kind} takes a {expected}, not a {type(detail).__name__}")
    # Through the kind's reader, so the alert in hand is the one every later
    # command reads back (a schedule's outcome, say, comes from its kind).
    detail = parse(detail.to_json() if detail is not None else {})
    alert = Alert(
        id=store.alert_id(key),
        key=key,
        kind=kind,
        severity=severity or CATALOGUE[kind].severity,
        at=clock.iso(clock.now()),
        host=socket.gethostname(),
        detail=detail,
        campaign=campaign,
        muted=campaign is not None and is_muted(Path(campaign.tasks_path)),
    )
    try:
        if not store.create(alert):
            return None
        store.prune()
    except OSError as e:
        logger.warning(f"could not record the alert {alert.subject!r} in {store.store_dir()}: {e}")
        return None
    logger.debug(f"alert {alert.id[:12]} {kind}: {alert.subject}")
    return delivery.push(alert)


def campaign_started(tasks_path: Path, detail: CampaignStarted) -> Alert | None:
    """``campaign.started``, from the node of the campaign's first task.

    Emitted on the node, so it can be mailed at once.  The key is the
    tasks.json alone: a campaign starts once, and the claim that picks the
    first task (`submit.slurm.report_start`) is what keeps the others from
    trying; a campaign extended later does not start again.
    """
    try:
        campaign: CampaignRef | None = campaign_ref(tasks_path)
    except (OSError, json.JSONDecodeError, KeyError):
        campaign = None  # the alert matters more than its subject line
    return emit(
        "campaign.started",
        key=f"campaign.started:{tasks_path.resolve()}",
        detail=detail,
        campaign=campaign,
    )


def campaign_finished(data: TasksFile, tasks_path: Path) -> Alert | None:
    """``campaign.finished``, if nothing in `data` is ``pending`` or ``submitted``.

    The key is the tasks.json and its task count: a finished campaign can only
    become unfinished again by ``build --extend``, which adds tasks, and then
    finishing again is a new event.
    """
    from scut.products import is_produced
    from scut.tasks import status_counts

    counts = status_counts(data)
    if counts.get("pending") or counts.get("submitted"):
        return None
    tasks = data["tasks"]
    failed = counts.get("failed", 0)
    declares = any(t.get("products") for t in tasks)
    not_produced = (
        sum(1 for t in tasks if t["status"] == "done" and not is_produced(t)) if declares else 0
    )
    return emit(
        "campaign.finished",
        key=f"campaign.finished:{tasks_path.resolve()}:{len(tasks)}",
        detail=CampaignFinished(counts=counts, tasks=len(tasks), not_produced=not_produced),
        campaign=campaign_ref(tasks_path, data),
        severity=Severity.WARNING if failed or not_produced else Severity.INFO,
    )


#: A local run's terminal outcome -> its alert kind.  `locked` has none: the
#: run that held the lock reports for itself.
SCHEDULE_KINDS = {
    "done": "schedule.done",
    "failed": "schedule.failed",
    "interrupted": "schedule.interrupted",
    "halted": "schedule.halted",
    "missed": "schedule.missed",
    "lost": "schedule.lost",
}


def schedule_ended(summary: dict[str, Any], tasks_path: Path) -> Alert | None:
    """The alert for a timed local run that ended as `summary` says.

    Keyed by the schedule id: a schedule ends once, and the runner and a later
    banner check (for `missed`) may both notice it.
    """
    kind = SCHEDULE_KINDS.get(str(summary.get("outcome")))
    if kind is None:
        return None
    try:
        campaign: CampaignRef | None = campaign_ref(tasks_path)
    except (OSError, json.JSONDecodeError, KeyError):
        # Its tasks.json is gone or unreadable: the alert matters more than its
        # subject line, which then names the schedule instead (`Alert.subject`).
        campaign = None
    return emit(
        kind,
        key=f"{kind}:{summary['id']}",
        detail=ScheduleEnded.from_json({k: v for k, v in summary.items() if k != "tasks_path"}),
        campaign=campaign,
    )


def wrapper_unstarted(tasks_path: Path, python: str, code: int, run_dir: Path) -> Alert | None:
    """``wrapper.unstarted``, from the node of a run whose wrapper never started.

    Keyed by campaign and interpreter: a bad one fails every task it is given,
    and thousands of alerts would say no more than the first.
    """
    return emit(
        "wrapper.unstarted",
        key=f"wrapper.unstarted:{tasks_path.resolve()}:{python}",
        detail=WrapperUnstarted(python=python, exit_code=code, run_dir=str(run_dir)),
        campaign=campaign_ref(tasks_path),
    )


def campaign_halted(
    tasks_path: Path, record: HaltRecord, data: TasksFile | None = None
) -> Alert | None:
    """``campaign.halted``, for the halt `record` of the campaign at `tasks_path`.

    Keyed by the halt's time and node, which every reader of one ``HALTED.json``
    sees alike: the node that halted it, the local runner and a later ``scut
    submit`` converge on one alert, and a halt after a resume is a new one.
    """
    at = record.to_json()["at"]  # as written, so every reader builds the same key
    key = f"campaign.halted:{tasks_path.resolve()}:{at}:{record.node}"
    if (store.store_dir() / f"{store.alert_id(key)}.json").exists():
        # The common case on a draining campaign; spare the store the write.
        return None
    return emit(
        "campaign.halted",
        key=key,
        detail=CampaignHalted(record),
        campaign=campaign_ref(tasks_path, data),
    )


def array_finished(
    tasks_path: Path, array_job_id: str, runs: list[FinishedRun | None], total: int
) -> Alert | None:
    """``array.finished``, from the tally tickets of the array's tasks (`scut.tally`);
    None in `runs` is a ticket that could not be read.

    Emitted on the node, by the array's last task, so it can be mailed at once.
    The failures are grouped by host: a node that fails everything sent to it
    shows up here, in the mail, rather than in the analysis weeks later.
    """
    from scut.tally import failures_by_host

    known = [r for r in runs if r is not None]
    failed = [r for r in known if r.exit_code != 0]
    positions = [r.position for r in known]
    try:
        data: TasksFile | None = json.loads(tasks_path.read_text())
        campaign: CampaignRef | None = campaign_ref(tasks_path, data)
    except (OSError, json.JSONDecodeError, KeyError):
        data, campaign = None, None
    return emit(
        "array.finished",
        key=f"array.finished:{tasks_path.resolve()}:{array_job_id}",
        detail=ArrayFinished(
            array_job_id=array_job_id,
            tasks=len(runs),
            failed=len(failed),
            total=total,
            span=(min(positions), max(positions)) if positions else None,
            failed_by_host=failures_by_host(known),
            failed_run_dirs=[r.run_dir for r in failed[:ARRAY_FAILED_DIRS]],
            failed_runs=_failed_runs(data, failed[:ARRAY_FAILED_DIRS]),
            unreadable=len(runs) - len(known),
            look=f"scut status {tasks_path}; scut nodes {tasks_path}",
        ),
        campaign=campaign,
        severity=Severity.WARNING if failed or len(known) < len(runs) else Severity.INFO,
    )


def _failed_runs(data: TasksFile | None, failed: list[FinishedRun]) -> list[FailedRun]:
    """The tasks of `failed` runs, from tasks.json; a position it lacks is left out."""
    if data is None:
        return []
    tasks = data["tasks"]
    return [
        FailedRun(
            position=r.position,
            program=tasks[r.position - 1]["program"],
            factors=tasks[r.position - 1]["factors"],
            input=tasks[r.position - 1]["file"],
        )
        for r in failed
        if 0 < r.position <= len(tasks)
    ]


def postprocess_ended(
    tasks_path: Path,
    generation: int,
    outcome: dict[str, Any],
    directory: Path,
    oom: Sequence[OomRun] = (),
) -> Alert | None:
    """``postprocess.finished`` or ``postprocess.failed``, from a generation's
    ``outcome.json``, and what the hook saw of the campaign as a whole: `oom` are
    the tasks that exited 0 with a step Slurm ended OUT_OF_MEMORY (#100).

    Any of those makes it a warning, even for a hook that succeeded: the alert is
    the one place the user is told what scut noticed only after the work was done.

    Keyed by the generation: it ends once, and the hook's job and a local run
    never both report one.  Emitted on the node, so that the mail comes when the
    result has landed.
    """
    ok = outcome.get("exit_code") == 0 and outcome.get("signal") is None
    kind = "postprocess.finished" if ok else "postprocess.failed"
    try:
        campaign: CampaignRef | None = campaign_ref(tasks_path)
    except (OSError, json.JSONDecodeError, KeyError):
        campaign = None
    return emit(
        kind,
        key=f"postprocess:{tasks_path.resolve()}:{generation}",
        detail=PostprocessEnded(
            generation=generation,
            exit_code=outcome.get("exit_code"),
            signal=outcome.get("signal"),
            directory=str(directory),
            oom=list(oom[:OOM_LISTED]),
            oom_total=len(oom),
        ),
        campaign=campaign,
        severity=Severity.WARNING if oom and ok else None,
    )
