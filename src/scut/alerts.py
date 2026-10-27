"""Alerts: what scut noticed while nobody was watching, kept until someone has seen it.

An alert is one JSON file in a per-user store, ``$XDG_STATE_HOME/scut/alerts/``
(by default ``~/.local/state/scut/alerts/``).  The store works like an outbox:
emitting an alert only records it, and showing or pushing it is a separate
step, done by whichever process can: the emitting one, if it has a channel, and
the banner of any later scut command.  On a cluster the home directory is
shared by the login and compute nodes, so a node can emit too.

Design choices worth knowing about:

* **One file per alert, named by the hash of its key.**  Appending to a shared
  log is not atomic across machines over NFS; creating one file is.  Several
  observers of one event (a runner and a later ``scut submit``, say) build the
  same key, so they converge on one alert.
* **Emitting never overwrites.**  The record is written to a temporary file and
  then hard-linked to its final name, which fails if that name exists.  A rename
  would silently replace an alert that had already been acknowledged.
* **Alerts never break the thing that emitted them.**  A full disk or an
  unwritable store is a logged warning; the run or command goes on.
* Acknowledged alerts older than `PRUNE_AFTER` are removed whenever the store
  is written, so it does not grow without bound.
* **Pushing is `scut.notify`'s.**  A new alert is pushed at once by the process
  that emitted it, to the channels in the user's ``alerts.toml``; a push that
  failed is retried by the banner of later commands.

``wrap.py`` does not emit: it is stdlib-only.  It writes its campaign files,
and scut code turns those into alerts.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

from . import clock
from .config import Refusal, ScutError
from .model import Alert, AlertsConfig, AlertSeverity, CampaignRef, TasksFile

#: Every kind of alert, with its usual severity.  ``agent_help.md`` must
#: document each one; a test holds it to that.
CATALOGUE: dict[str, AlertSeverity] = {
    # Nothing is pending or submitted any more; a warning if any task failed.
    "campaign.finished": "info",
    # Every task of one Slurm array has finished; a warning if any failed.
    "array.finished": "info",
    # A dependency changed under a running campaign (#5).
    "campaign.halted": "error",
    # A timed local run (`submit --local --at`) ...
    "schedule.done": "info",  # ... finished cleanly;
    "schedule.failed": "error",  # ... ran and tasks failed, or refused to start;
    "schedule.interrupted": "warning",  # ... was cut off by --until or a signal;
    "schedule.halted": "error",  # ... stopped on a dependency change (#5);
    "schedule.missed": "warning",  # ... started too late, or never;
    "schedule.lost": "error",  # ... started and never recorded an end.
}

SEVERITIES: tuple[AlertSeverity, ...] = ("info", "warning", "error")
PRUNE_AFTER = timedelta(days=90)
SUBJECT_MAX = 100


def store_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "scut" / "alerts"


def alert_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def campaign_ref(tasks_path: Path, data: TasksFile | None = None) -> CampaignRef:
    """The campaign of `tasks_path`, for an alert's subject and record."""
    if data is None:
        data = json.loads(tasks_path.read_text())
    return {
        "tasks_path": str(tasks_path),
        "experiment_name": data["slurm"].get("experiment_name") or tasks_path.parent.parent.name,
        "version": tasks_path.parent.name,
    }


def subject(campaign: CampaignRef | None, what: str) -> str:
    """``<experiment>#<version>: <what>``, cut to one short line.

    Short because it is a banner line, a notification title, and a mail subject.
    """
    text = f"{campaign['experiment_name']}#{campaign['version']}: {what}" if campaign else what
    text = " ".join(text.split())
    return text if len(text) <= SUBJECT_MAX else text[: SUBJECT_MAX - 1] + "…"


def emit(
    kind: str,
    what: str,
    *,
    key: str,
    detail: dict[str, Any] | None = None,
    campaign: CampaignRef | None = None,
    severity: AlertSeverity | None = None,
) -> Alert | None:
    """Record an alert, unless one with this `key` exists.

    -> the new alert, or None if it already existed or could not be written.
    """
    if kind not in CATALOGUE:
        raise ValueError(f"{kind!r} is not in alerts.CATALOGUE")
    alert: Alert = {
        "id": alert_id(key),
        "key": key,
        "kind": kind,
        "severity": severity or CATALOGUE[kind],
        "at": clock.iso(clock.now()),
        "host": socket.gethostname(),
        "subject": subject(campaign, what),
        "detail": detail or {},
    }
    if campaign:
        alert["campaign"] = campaign
    try:
        if not _create(alert):
            return None
        prune()
    except OSError as e:
        logger.warning(f"could not record the alert {alert['subject']!r} in {store_dir()}: {e}")
        return None
    logger.debug(f"alert {alert['id'][:12]} {kind}: {alert['subject']}")
    _push(alert)
    return alert


def _config() -> AlertsConfig | None:
    """The push config, or None without one; a broken one is a warning, here."""
    from . import notify

    try:
        return notify.load()
    except ScutError as e:
        logger.warning(f"alerts are not pushed: {e}")
        return None


def _push(alert: Alert) -> None:
    """Deliver a new alert to the configured channels at once (see `scut.notify`)."""
    from . import notify

    cfg = _config()
    if cfg is not None and notify.deliver(alert, cfg):
        _save_delivery(alert)


def _save_delivery(alert: Alert) -> None:
    try:
        rewrite(alert)
    except OSError as e:  # the push happened; only its record is lost
        logger.warning(f"could not record the delivery of alert {alert['id'][:12]}: {e}")


def retry_pushes(current: datetime | None = None) -> None:
    """Retry pushes that failed, for unacknowledged alerts younger than
    `notify.GIVE_UP_AFTER`; mark older ones as given up."""
    from . import host, notify

    cfg = _config()
    if cfg is None:
        return
    if cfg.desktop and host.has_slurm():
        _say_once(
            "desktop-on-slurm",
            f"{notify.config_path()} sets up [desktop], but this machine has Slurm: there "
            f"is no desktop session on a login node; use [mail] here",
        )
    current = current or clock.now()
    for a in unacknowledged():
        if current - datetime.fromisoformat(a["at"]) >= notify.GIVE_UP_AFTER:
            changed = notify.give_up_if_due(a, current)
        else:
            changed = notify.deliver(a, cfg, current=current, retrying=True)
        if changed:
            _save_delivery(a)


def _say_once(name: str, message: str) -> None:
    """A warning that is logged once per user, remembered by a file in the state dir."""
    marker = store_dir().parent / f"said-{name}"
    if marker.exists():
        return
    logger.warning(message)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()


def _create(alert: Alert) -> bool:
    """Write `alert` under its id unless that file exists.  -> whether it was created."""
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    final = d / f"{alert['id']}.json"
    tmp = d / f".{alert['id']}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(alert, indent=2), encoding="utf-8")
    try:
        # A hard link is created atomically and fails if the name is taken,
        # also over NFS; this is what makes two emitters converge on one alert.
        os.link(tmp, final)
    except FileExistsError:
        return False
    finally:
        tmp.unlink()
    return True


def rewrite(alert: Alert) -> None:
    """Replace an existing alert's file, e.g. to acknowledge it."""
    final = store_dir() / f"{alert['id']}.json"
    tmp = final.with_name(f".{alert['id']}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(alert, indent=2), encoding="utf-8")
    tmp.replace(final)


def load_all() -> list[Alert]:
    """Every alert in the store, oldest first.  A file that cannot be read is skipped."""
    out: list[Alert] = []
    d = store_dir()
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        try:
            out.append(json.loads(f.read_text()))
        except (OSError, json.JSONDecodeError) as e:
            logger.debug(f"skipping unreadable alert {f}: {e}")
    return sorted(out, key=lambda a: (a["at"], a["id"]))


def unacknowledged() -> list[Alert]:
    return [a for a in load_all() if not a.get("acked_at")]


def ack(ids: list[str], *, every: bool = False) -> list[Alert]:
    """Acknowledge alerts by id, or a unique prefix of one; or all of them.

    -> the alerts acknowledged now.  Unknown or ambiguous ids are refused
    before anything is written.
    """
    alerts = load_all()
    if every:
        targets = [a for a in alerts if not a.get("acked_at")]
    else:
        targets = []
        for prefix in ids:
            matches = [a for a in alerts if a["id"].startswith(prefix)]
            if len(matches) != 1:
                raise Refusal(
                    f"{prefix!r} matches {len(matches)} alerts, not one",
                    "`scut alerts --all --json` lists every alert with its id",
                )
            targets += [a for a in matches if not a.get("acked_at")]
    stamp = clock.iso(clock.now())
    for a in targets:
        a["acked_at"] = stamp
        rewrite(a)
    prune()
    return targets


def prune(current: datetime | None = None) -> int:
    """Remove alerts acknowledged more than `PRUNE_AFTER` ago.  -> how many."""
    cutoff = (current or clock.now()) - PRUNE_AFTER
    removed = 0
    for a in load_all():
        acked = a.get("acked_at")
        if acked and datetime.fromisoformat(acked) < cutoff:
            (store_dir() / f"{a['id']}.json").unlink(missing_ok=True)
            removed += 1
    return removed


# --------------------------------------------------------------------------
# the alerts scut emits, built in one place so every emitter builds the same key
# --------------------------------------------------------------------------


def campaign_finished(data: TasksFile, tasks_path: Path) -> Alert | None:
    """``campaign.finished``, if nothing in `data` is ``pending`` or ``submitted``.

    The key is the tasks.json and its task count: a finished campaign can only
    become unfinished again by ``build --extend``, which adds tasks, and then
    finishing again is a new event.
    """
    from .products import is_produced
    from .tasks import status_counts

    counts = status_counts(data)
    if counts.get("pending") or counts.get("submitted"):
        return None
    tasks = data["tasks"]
    failed = counts.get("failed", 0)
    declares = any(t.get("products") for t in tasks)
    not_produced = (
        sum(1 for t in tasks if t["status"] == "done" and not is_produced(t)) if declares else 0
    )
    what = f"finished, {counts.get('done', 0)} of {len(tasks)} done"
    what += f", {failed} failed" if failed else ""
    what += f", {not_produced} done but not produced" if not_produced else ""
    return emit(
        "campaign.finished",
        what,
        key=f"campaign.finished:{tasks_path.resolve()}:{len(tasks)}",
        detail={"counts": counts, "not_produced": not_produced},
        campaign=campaign_ref(tasks_path, data),
        severity="warning" if failed or not_produced else "info",
    )


#: A local run's terminal outcome -> its alert kind.  `locked` has none: the
#: run that held the lock reports for itself.
SCHEDULE_KINDS = {
    "done": "schedule.done",
    "failed": "schedule.failed",
    "interrupted": "schedule.interrupted",
    "missed": "schedule.missed",
    "lost": "schedule.lost",
}


def schedule_ended(summary: dict[str, Any], tasks_path: Path) -> Alert | None:
    """The alert for a timed local run that ended as `summary` says.

    Keyed by the schedule id: a schedule ends once, and the runner and a later
    banner check (for `missed`) may both notice it.
    """
    state = summary.get("outcome")
    kind = SCHEDULE_KINDS.get(str(state))
    if kind is None:
        return None
    if summary.get("error"):
        what = f"timed run refused to start: {summary['error']}"
    elif state == "failed":
        what = f"timed run failed, {summary.get('failed', '?')} of {summary.get('ran', '?')} failed"
    elif state == "interrupted":
        what = (
            f"timed run interrupted ({summary.get('stop_reason')}), "
            f"{summary.get('pending_left', '?')} pending"
        )
    elif state == "done":
        what = f"timed run done, {summary.get('ran', 0)} ran"
    elif state == "missed":
        what = "timed run missed, never started in time"
    else:
        what = "timed run lost, started and never recorded an end"
    try:
        campaign: CampaignRef | None = campaign_ref(tasks_path)
    except (OSError, json.JSONDecodeError, KeyError):
        # Its tasks.json is gone or unreadable: the alert matters more than its
        # subject line, which then names the schedule instead.
        campaign, what = None, f"{summary['id']}: {what}"
    return emit(
        kind,
        what,
        key=f"{kind}:{summary['id']}",
        detail={k: v for k, v in summary.items() if k != "tasks_path"},
        campaign=campaign,
    )


# --------------------------------------------------------------------------
# the banner: the pull side, shown by every command
# --------------------------------------------------------------------------

BANNER_SUBJECTS = 3


def check_schedules() -> None:
    """Emit the schedule alerts that nobody records: ``lost``, and a timer that
    never fired.  Only on a machine without Slurm, the only kind that runs them."""
    from . import host, systemd

    if host.has_slurm():
        return
    for ended in systemd.ended_unrecorded():
        schedule_ended(ended, Path(ended["tasks_path"]))


def banner() -> list[str]:
    """The lines to show on stderr after a command; acknowledges the ``info`` ones.

    Warnings and errors stay until acknowledged with ``scut alerts ack``;
    ``info`` (a campaign that finished cleanly) is news once, then done.
    """
    check_schedules()
    retry_pushes()
    pending = unacknowledged()
    news = [a for a in pending if a["severity"] == "info"]
    serious = [a for a in pending if a["severity"] != "info"]
    lines = [f"scut: {a['subject']}" for a in news]
    if serious:
        lines.append(f"scut: {len(serious)} unacknowledged alert(s):")
        lines += [f"  {a['severity']:<7s} {a['subject']}" for a in serious[-BANNER_SUBJECTS:]]
        if len(serious) > BANNER_SUBJECTS:
            lines.append(f"  ... and {len(serious) - BANNER_SUBJECTS} older")
        lines.append("  `scut alerts` lists them; `scut alerts ack ID` or `--all` clears them")
    if news:
        ack([a["id"] for a in news])
    return lines


def array_finished(
    tasks_path: Path, array_job_id: str, records: list[dict[str, Any] | None], total: int
) -> Alert | None:
    """``array.finished``, from the records of the array's tasks (`scut.tally`).

    Emitted on the node, by the array's last task, so it can be mailed at once.
    The failures are grouped by host: a node that fails everything sent to it
    shows up here, in the mail, rather than in the analysis weeks later.
    """
    from .tally import failures_by_host

    known = [r for r in records if r is not None]
    failed = [r for r in known if r.get("exit_code") != 0]
    positions = [int(r["position"]) for r in known]
    span = f"tasks {min(positions)}-{max(positions)} of {total}" if positions else "an array"
    what = f"{span} finished, {len(failed)} failed"
    detail: dict[str, Any] = {
        "array_job_id": array_job_id,
        "tasks": len(records),
        "failed": len(failed),
    }
    if failed:
        detail["failed_by_host"] = failures_by_host(known)
        detail["failed_run_dirs"] = [r.get("run_dir") for r in failed[:20]]
    if len(known) < len(records):
        detail["unreadable"] = len(records) - len(known)
    detail["look"] = f"scut status {tasks_path}; scut nodes {tasks_path}"
    try:
        campaign: CampaignRef | None = campaign_ref(tasks_path)
    except (OSError, json.JSONDecodeError, KeyError):
        campaign = None
    return emit(
        "array.finished",
        what,
        key=f"array.finished:{tasks_path.resolve()}:{array_job_id}",
        detail=detail,
        campaign=campaign,
        severity="warning" if failed or len(known) < len(records) else "info",
    )
