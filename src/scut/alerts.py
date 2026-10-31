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

An `Alert` is a dataclass, not a ``TypedDict`` like ``tasks.json``'s records:
it has behaviour (its subject line is rendered from its kind and detail, and
severities compare), and it is read and written in exactly one place, this
module's `Alert.from_json` and `Alert.to_json`.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import socket
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from . import clock
from .config import Refusal, ScutError
from .model import HaltRecord, TasksFile

if TYPE_CHECKING:
    from .notify import AlertsConfig

PRUNE_AFTER = timedelta(days=90)
SUBJECT_MAX = 100


class Severity(IntEnum):
    """How much an alert matters, ordered so that code asks "at least a warning?"
    (``>= WARNING``) rather than listing names.  The values are `logging`'s, which
    leaves room for a tier in between (or a ``debug`` one below) without renumbering.
    Stored by its lower-case name, which is what users and agents see."""

    INFO = 20
    WARNING = 30
    ERROR = 40

    @property
    def label(self) -> str:
        return self.name.lower()

    @classmethod
    def from_label(cls, label: str) -> Severity:
        return cls[label.upper()]


@dataclass(frozen=True, slots=True)
class CampaignRef:
    """Which campaign an alert is about; see `campaign_ref`."""

    tasks_path: str
    experiment_name: str
    #: The numbered campaign directory's name.
    version: str


# --------------------------------------------------------------------------
# what each kind says: `<what>` in `<experiment>#<version>: <what>`, from its detail
# --------------------------------------------------------------------------


def _campaign_finished(d: dict[str, Any]) -> str:
    counts = d.get("counts", {})
    what = f"finished, {counts.get('done', 0)} of {d.get('tasks', '?')} done"
    what += f", {counts['failed']} failed" if counts.get("failed") else ""
    what += f", {d['not_produced']} done but not produced" if d.get("not_produced") else ""
    return what


def _schedule_failed(d: dict[str, Any]) -> str:
    if d.get("error"):
        return f"timed run refused to start: {d['error']}"
    return f"timed run failed, {d.get('failed', '?')} of {d.get('ran', '?')} failed"


def _changed(changed: list[dict[str, Any]]) -> str:
    """``solver changed`` or ``solver, scut-wrapper changed``, from a halt's changes."""
    names = sorted({str(c.get("dependency")) for c in changed})
    return f"{', '.join(names) or 'a dependency'} changed"


def _schedule_interrupted(d: dict[str, Any]) -> str:
    return f"timed run interrupted ({d.get('stop_reason')}), {d.get('pending_left', '?')} pending"


def _array_finished(d: dict[str, Any]) -> str:
    span = d.get("span")
    where = f"tasks {span[0]}-{span[1]} of {d.get('total', '?')}" if span else "an array"
    return f"{where} finished, {d.get('failed', '?')} failed"


@dataclass(frozen=True, slots=True)
class Kind:
    """One row of `CATALOGUE`."""

    #: The usual severity; an emitter may raise it (`campaign.finished` with failures).
    severity: Severity
    #: Renders an alert's detail as the ``<what>`` of its subject line.
    what: Callable[[dict[str, Any]], str]
    #: What an alert of this kind means, for someone who has not seen one before.
    #: ``agent_help.md``'s table says exactly this; a test holds it to that.
    means: str


#: Every kind of alert: the one place a kind is described.  ``scut alerts kinds``
#: prints it, and ``scut alerts show`` adds a kind's `Kind.means` to an alert.
CATALOGUE: dict[str, Kind] = {
    "campaign.finished": Kind(
        severity=Severity.INFO,
        what=_campaign_finished,
        means="nothing is `pending` or `submitted` any more",
    ),
    "array.finished": Kind(
        severity=Severity.INFO,
        what=_array_finished,
        means="every task of one Slurm array has finished; `detail` counts failures "
        "per node (`failed_by_host`)",
    ),
    "campaign.halted": Kind(
        severity=Severity.ERROR,
        what=lambda d: f"halted, {_changed(d.get('changed', []))}",
        means="a dependency changed under a running campaign",
    ),
    "schedule.done": Kind(
        severity=Severity.INFO,
        what=lambda d: f"timed run done, {d.get('ran', 0)} ran",
        means="a timed local run finished cleanly",
    ),
    "schedule.failed": Kind(
        severity=Severity.ERROR,
        what=_schedule_failed,
        means="a timed local run ran and tasks failed, or it refused to start "
        "(see its `detail.error`)",
    ),
    "schedule.interrupted": Kind(
        severity=Severity.WARNING,
        what=_schedule_interrupted,
        means="a timed local run was cut off by `--until` or a signal; "
        "its tasks are `pending` again",
    ),
    "schedule.halted": Kind(
        severity=Severity.ERROR,
        what=lambda d: f"timed run halted, {_changed(d.get('halt', {}).get('changed', []))}",
        means="a timed local run was stopped by a dependency change",
    ),
    "schedule.missed": Kind(
        severity=Severity.WARNING,
        what=lambda d: "timed run missed, never started in time",
        means="a timed local run started too late and was skipped, or its timer never fired",
    ),
    "schedule.lost": Kind(
        severity=Severity.ERROR,
        what=lambda d: "timed run lost, started and never recorded an end",
        means="a timed local run started and never recorded an end (reboot, OOM)",
    ),
}


@dataclass(frozen=True, slots=True)
class DeliveryFailure:
    """Why an alert has not reached a channel yet; see `notify.deliver`."""

    first: str
    last: str
    error: str
    #: Set once retrying stopped (`notify.GIVE_UP_AFTER` after the alert).
    gave_up: bool = False


@dataclass(frozen=True, slots=True)
class Alert:
    """One alert in the per-user store (``<store_dir>/<id>.json``)."""

    #: sha256 of `key`, and the file's name.
    id: str
    #: What makes two observations of one event the same alert.
    key: str
    #: One of `CATALOGUE`.
    kind: str
    severity: Severity
    #: When, and on which machine, it was noticed.
    at: str
    host: str
    #: Per-kind fields: counts, the schedule id, ...; what `subject` is rendered from.
    detail: dict[str, Any]
    campaign: CampaignRef | None = None
    acked_at: str | None = None
    #: Channel name -> when it was pushed there (see `scut.notify`).
    delivered: dict[str, str] = dataclasses.field(default_factory=dict)
    #: Channel name -> what went wrong pushing it there, until it is delivered.
    failed_deliveries: dict[str, DeliveryFailure] = dataclasses.field(default_factory=dict)
    #: Fields this scut does not know, kept so that acknowledging an alert a
    #: newer scut wrote does not drop them: the store outlives scut versions.
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def means(self) -> str:
        kind = CATALOGUE.get(self.kind)
        return kind.means if kind else "a kind this scut does not know; a newer scut wrote it"

    @property
    def subject(self) -> str:
        """``<experiment>#<version>: <what>``, cut to one short line.

        Short because it is a banner line, a notification title, and a mail
        subject.  A schedule alert whose tasks.json is gone names the schedule.
        """
        if self.kind not in CATALOGUE:  # written by a newer scut: show what it said
            return str(self.unknown.get("subject", self.kind))
        what = CATALOGUE[self.kind].what(self.detail)
        if self.campaign:
            what = f"{self.campaign.experiment_name}#{self.campaign.version}: {what}"
        elif "id" in self.detail:
            what = f"{self.detail['id']}: {what}"
        text = " ".join(what.split())
        return text if len(text) <= SUBJECT_MAX else text[: SUBJECT_MAX - 1] + "…"

    def to_json(self) -> dict[str, Any]:
        """The stored record; ``subject`` included, for readers that are not scut."""
        out: dict[str, Any] = {
            **self.unknown,
            "id": self.id,
            "key": self.key,
            "kind": self.kind,
            "severity": self.severity.label,
            "at": self.at,
            "host": self.host,
            "subject": self.subject,
            "detail": self.detail,
        }
        if self.campaign:
            out["campaign"] = dataclasses.asdict(self.campaign)
        if self.acked_at:
            out["acked_at"] = self.acked_at
        if self.delivered:
            out["delivered"] = self.delivered
        if self.failed_deliveries:
            out["failed_deliveries"] = {
                name: dataclasses.asdict(f) for name, f in self.failed_deliveries.items()
            }
        return out

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> Alert:
        """The inverse of `to_json`.  ``subject`` is rendered again, unless the
        kind is one this scut does not know."""
        known = {f.name for f in dataclasses.fields(cls)}
        campaign = record.get("campaign")
        return cls(
            id=record["id"],
            key=record["key"],
            kind=record["kind"],
            severity=Severity.from_label(record["severity"]),
            at=record["at"],
            host=record["host"],
            detail=record["detail"],
            campaign=CampaignRef(**campaign) if campaign else None,
            acked_at=record.get("acked_at"),
            delivered=record.get("delivered", {}),
            failed_deliveries={
                name: DeliveryFailure(**f)
                for name, f in record.get("failed_deliveries", {}).items()
            },
            unknown={k: v for k, v in record.items() if k not in known},
        )


def store_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "scut" / "alerts"


def alert_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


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
    detail: dict[str, Any] | None = None,
    campaign: CampaignRef | None = None,
    severity: Severity | None = None,
) -> Alert | None:
    """Record an alert, unless one with this `key` exists.

    -> the new alert, or None if it already existed or could not be written.
    """
    if kind not in CATALOGUE:
        raise ValueError(f"{kind!r} is not in alerts.CATALOGUE")
    alert = Alert(
        id=alert_id(key),
        key=key,
        kind=kind,
        severity=severity or CATALOGUE[kind].severity,
        at=clock.iso(clock.now()),
        host=socket.gethostname(),
        detail=detail or {},
        campaign=campaign,
    )
    try:
        if not _create(alert):
            return None
        prune()
    except OSError as e:
        logger.warning(f"could not record the alert {alert.subject!r} in {store_dir()}: {e}")
        return None
    logger.debug(f"alert {alert.id[:12]} {kind}: {alert.subject}")
    return _push(alert)


def _config() -> AlertsConfig | None:
    """The push config, or None without one; a broken one is a warning, here."""
    from . import notify

    try:
        return notify.load()
    except ScutError as e:
        logger.warning(f"alerts are not pushed: {e}")
        return None


def _push(alert: Alert) -> Alert:
    """Deliver a new alert to the configured channels at once (see `scut.notify`).

    -> the alert as it now stands, with its delivery record."""
    from . import notify

    cfg = _config()
    if cfg is None:
        return alert
    updated = notify.deliver(alert, cfg)
    if updated is None:
        return alert
    _save_delivery(updated)
    return updated


def _save_delivery(alert: Alert) -> None:
    try:
        rewrite(alert)
    except OSError as e:  # the push happened; only its record is lost
        logger.warning(f"could not record the delivery of alert {alert.id[:12]}: {e}")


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
        if current - datetime.fromisoformat(a.at) >= notify.GIVE_UP_AFTER:
            updated = notify.give_up_if_due(a, current)
        else:
            updated = notify.deliver(a, cfg, current=current, retrying=True)
        if updated is not None:
            _save_delivery(updated)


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
    final = d / f"{alert.id}.json"
    tmp = d / f".{alert.id}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(alert.to_json(), indent=2), encoding="utf-8")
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
    final = store_dir() / f"{alert.id}.json"
    tmp = final.with_name(f".{alert.id}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(alert.to_json(), indent=2), encoding="utf-8")
    tmp.replace(final)


def load_all() -> list[Alert]:
    """Every alert in the store, oldest first.  A file that cannot be read is skipped."""
    out: list[Alert] = []
    d = store_dir()
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        try:
            out.append(Alert.from_json(json.loads(f.read_text())))
        except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError) as e:
            # KeyError and the rest: a record that is not an alert this scut can read.
            logger.debug(f"skipping unreadable alert {f}: {e!r}")
    return sorted(out, key=lambda a: (a.at, a.id))


def unacknowledged() -> list[Alert]:
    return [a for a in load_all() if not a.acked_at]


def find(prefix: str, alerts: list[Alert] | None = None) -> Alert:
    """The one alert whose id starts with `prefix`; refused if not exactly one."""
    matches = [a for a in (load_all() if alerts is None else alerts) if a.id.startswith(prefix)]
    if len(matches) != 1:
        raise Refusal(
            f"{prefix!r} matches {len(matches)} alerts, not one",
            "`scut alerts --all --json` lists every alert with its id",
        )
    return matches[0]


def ack(ids: list[str], *, every: bool = False) -> list[Alert]:
    """Acknowledge alerts by id, or a unique prefix of one; or all of them.

    -> the alerts acknowledged now.  Unknown or ambiguous ids are refused
    before anything is written.
    """
    alerts = load_all()
    if every:
        targets = [a for a in alerts if not a.acked_at]
    else:
        found = [find(prefix, alerts) for prefix in ids]
        targets = [a for a in found if not a.acked_at]
    stamp = clock.iso(clock.now())
    acked = [dataclasses.replace(a, acked_at=stamp) for a in targets]
    for a in acked:
        rewrite(a)
    prune()
    return acked


def prune(current: datetime | None = None) -> int:
    """Remove alerts acknowledged more than `PRUNE_AFTER` ago.  -> how many."""
    cutoff = (current or clock.now()) - PRUNE_AFTER
    removed = 0
    for a in load_all():
        if a.acked_at and datetime.fromisoformat(a.acked_at) < cutoff:
            (store_dir() / f"{a.id}.json").unlink(missing_ok=True)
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
    return emit(
        "campaign.finished",
        key=f"campaign.finished:{tasks_path.resolve()}:{len(tasks)}",
        detail={"counts": counts, "tasks": len(tasks), "not_produced": not_produced},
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
        detail={k: v for k, v in summary.items() if k != "tasks_path"},
        campaign=campaign,
    )


def campaign_halted(
    tasks_path: Path, record: HaltRecord, data: TasksFile | None = None
) -> Alert | None:
    """``campaign.halted``, for the halt `record` of the campaign at `tasks_path`.

    Keyed by the halt's time and node, which every reader of one ``HALTED.json``
    sees alike: the node that halted it, the local runner and a later ``scut
    submit`` converge on one alert, and a halt after a resume is a new one.
    """
    detail = record.to_json()
    key = f"campaign.halted:{tasks_path.resolve()}:{detail['at']}:{record.node}"
    if (store_dir() / f"{alert_id(key)}.json").exists():
        # The common case on a draining campaign; spare the store the write.
        return None
    return emit(
        "campaign.halted",
        key=key,
        detail=detail,
        campaign=campaign_ref(tasks_path, data),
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
    news = [a for a in pending if a.severity <= Severity.INFO]
    serious = [a for a in pending if a.severity >= Severity.WARNING]
    lines = [f"scut: {a.subject}" for a in news]
    if serious:
        lines.append(f"scut: {len(serious)} unacknowledged alert(s):")
        lines += [f"  {a.severity.label:<7s} {a.subject}" for a in serious[-BANNER_SUBJECTS:]]
        if len(serious) > BANNER_SUBJECTS:
            lines.append(f"  ... and {len(serious) - BANNER_SUBJECTS} older")
        lines.append("  `scut alerts` lists them; `scut alerts ack ID` or `--all` clears them")
    if news:
        ack([a.id for a in news])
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
    detail: dict[str, Any] = {
        "array_job_id": array_job_id,
        "tasks": len(records),
        "failed": len(failed),
        "total": total,
    }
    if positions:
        detail["span"] = [min(positions), max(positions)]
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
        key=f"array.finished:{tasks_path.resolve()}:{array_job_id}",
        detail=detail,
        campaign=campaign,
        severity=Severity.WARNING if failed or len(known) < len(records) else Severity.INFO,
    )
