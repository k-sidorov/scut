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
from collections.abc import Callable, Iterable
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
    from .tally import FinishedRun

PRUNE_AFTER = timedelta(days=90)
SUBJECT_MAX = 100
#: How many failed runs an ``array.finished`` names; the rest are counted.
ARRAY_FAILED_DIRS = 20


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
# what each kind says: its detail, typed, and how that reads
# --------------------------------------------------------------------------
#
# Each kind's detail is a frozen dataclass with the same three methods:
# `what` (the ``<what>`` in the subject ``<experiment>#<version>: <what>``),
# `lines` (the body of a push), and `to_json` (the stored ``detail`` object,
# which agents read, so its format is a contract).  Code that shows an alert
# calls those methods and never looks inside the JSON: what a field means is
# said once, by the class that has it.
#
# `from_json` reads records written by any scut, so every field has a
# default: an older scut's record may lack one, and `test_alerts` renders
# every kind from an empty detail.  Fields it does not know are kept in
# `unknown` and written back, as for `Alert` itself.


def _int(record: dict[str, Any], key: str) -> int | None:
    value = record.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(record: dict[str, Any], key: str) -> str | None:
    value = record.get(key)
    return value if isinstance(value, str) else None


def _counts(value: object) -> dict[str, int]:
    """A JSON object of counts (status -> n, host -> n); anything else is no counts."""
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, int)}


def _unknown(record: dict[str, Any], known: Iterable[str]) -> dict[str, Any]:
    names = set(known)
    return {k: v for k, v in record.items() if k not in names}


def _halt(value: object) -> HaltRecord | None:
    """A halt record as ``HALTED.json`` has it, or None if this is not one."""
    if not isinstance(value, dict):
        return None
    try:
        return HaltRecord.from_json(value)
    except (KeyError, ValueError, TypeError):
        return None


def _changed(halt: HaltRecord | None) -> str:
    """``solver changed`` or ``solver, scut-wrapper changed``."""
    names = sorted({c.dependency for c in halt.changed}) if halt else []
    return f"{', '.join(names) or 'a dependency'} changed"


@dataclass(frozen=True, slots=True)
class CampaignFinished:
    """``campaign.finished``: the campaign's final counts."""

    #: Task status -> how many (``done``, ``failed``, ...).
    counts: dict[str, int] = dataclasses.field(default_factory=dict)
    #: How many tasks the campaign has.
    tasks: int | None = None
    #: Tasks ``done`` whose declared products are missing (`scut.products`).
    not_produced: int = 0
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    def what(self) -> str:
        done, failed = self.counts.get("done", 0), self.counts.get("failed", 0)
        what = f"finished, {done} of {'?' if self.tasks is None else self.tasks} done"
        what += f", {failed} failed" if failed else ""
        what += f", {self.not_produced} done but not produced" if self.not_produced else ""
        return what

    def lines(self) -> list[str]:
        out = [f"tasks: {'?' if self.tasks is None else self.tasks}"]
        out += [f"  {status}: {n}" for status, n in sorted(self.counts.items())]
        if self.not_produced:
            out.append(f"done but not produced: {self.not_produced}")
        return out

    def to_json(self) -> dict[str, Any]:
        out = {**self.unknown, "counts": self.counts, "not_produced": self.not_produced}
        if self.tasks is not None:
            out["tasks"] = self.tasks
        return out

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> CampaignFinished:
        return cls(
            counts=_counts(record.get("counts")),
            tasks=_int(record, "tasks"),
            not_produced=_int(record, "not_produced") or 0,
            unknown=_unknown(record, ("counts", "tasks", "not_produced")),
        )


@dataclass(frozen=True, slots=True)
class ArrayFinished:
    """``array.finished``: one Slurm array's tasks, from their tally tickets."""

    array_job_id: str | None = None
    #: How many tasks the array has.
    tasks: int | None = None
    #: How many of them exited nonzero.
    failed: int | None = None
    #: How many tasks the whole campaign has.
    total: int | None = None
    #: The first and last 1-based task positions in the array.
    span: tuple[int, int] | None = None
    #: Host -> how many runs failed there, most first: a broken node shows here.
    failed_by_host: dict[str, int] = dataclasses.field(default_factory=dict)
    #: The run dirs of the first failed runs (at most `ARRAY_FAILED_DIRS`).
    failed_run_dirs: list[str] = dataclasses.field(default_factory=list)
    #: Tickets that could not be read (their tasks are counted, not described).
    unreadable: int = 0
    #: The commands to look further.
    look: str | None = None
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    def what(self) -> str:
        where = "an array"
        if self.span:
            total = "?" if self.total is None else self.total
            where = f"tasks {self.span[0]}-{self.span[1]} of {total}"
        return f"{where} finished, {'?' if self.failed is None else self.failed} failed"

    def lines(self) -> list[str]:
        out = [f"array job: {self.array_job_id or '?'}, {self.tasks or '?'} tasks"]
        if self.failed_by_host:
            out.append("failed, per node:")
            out += [f"  {host}: {n}" for host, n in self.failed_by_host.items()]
        if self.failed_run_dirs:
            out.append("failed runs:")
            out += [f"  {d}" for d in self.failed_run_dirs]
        if self.unreadable:
            out.append(f"tasks whose ticket could not be read: {self.unreadable}")
        if self.look:
            out.append(f"look: {self.look}")
        return out

    def to_json(self) -> dict[str, Any]:
        out = {
            **self.unknown,
            "array_job_id": self.array_job_id,
            "tasks": self.tasks,
            "failed": self.failed,
            "total": self.total,
        }
        # The rest only when there is something to say, as when first written.
        if self.span:
            out["span"] = list(self.span)
        if self.failed_by_host:
            out["failed_by_host"] = self.failed_by_host
        if self.failed_run_dirs:
            out["failed_run_dirs"] = self.failed_run_dirs
        if self.unreadable:
            out["unreadable"] = self.unreadable
        if self.look:
            out["look"] = self.look
        return out

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> ArrayFinished:
        span = record.get("span")
        dirs = record.get("failed_run_dirs")
        return cls(
            array_job_id=_str(record, "array_job_id"),
            tasks=_int(record, "tasks"),
            failed=_int(record, "failed"),
            total=_int(record, "total"),
            span=(span[0], span[1]) if isinstance(span, list) and len(span) == 2 else None,
            failed_by_host=_counts(record.get("failed_by_host")),
            failed_run_dirs=[str(d) for d in dirs] if isinstance(dirs, list) else [],
            unreadable=_int(record, "unreadable") or 0,
            look=_str(record, "look"),
            unknown=_unknown(record, [f.name for f in dataclasses.fields(cls)]),
        )


@dataclass(frozen=True, slots=True)
class CampaignHalted:
    """``campaign.halted``: the campaign's ``HALTED.json``, as it was."""

    #: None when the stored record is not one this scut can read; it is then
    #: kept, whole, in `unknown`.
    record: HaltRecord | None = None
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    def what(self) -> str:
        return f"halted, {_changed(self.record)}"

    def lines(self) -> list[str]:
        return self.record.describe().splitlines() if self.record else []

    def to_json(self) -> dict[str, Any]:
        return self.record.to_json() if self.record else self.unknown

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> CampaignHalted:
        halt = _halt(record)
        return cls(record=halt) if halt else cls(unknown=record)


@dataclass(frozen=True, slots=True)
class ScheduleEnded:
    """``schedule.*``: how a timed local run ended; ``submit.local.RunSummary``'s record."""

    #: The schedule id.
    id: str | None = None
    #: done, failed, interrupted, halted, missed or lost: the kind's last word.
    outcome: str | None = None
    #: Why the run refused to start, for a ``schedule.failed`` that ran nothing.
    error: str | None = None
    #: Why it stopped early: a signal's name, or ``deadline`` for ``--until``.
    stop_reason: str | None = None
    #: Started by the run; of those, ``done`` and ``failed``.
    ran: int | None = None
    failed: int | None = None
    #: ``pending`` in the campaign afterwards.
    pending_left: int | None = None
    #: The campaign's halt, for ``schedule.halted``.
    halt: HaltRecord | None = None
    #: The rest of the run's record (``started_at``, ``done``, ...), kept as written.
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    def what(self) -> str:
        match self.outcome:
            case "done":
                what = f"timed run done, {self.ran or 0} ran"
            case "failed" if self.error:
                what = f"timed run refused to start: {self.error}"
            case "failed":
                failed, ran = _or_unknown(self.failed), _or_unknown(self.ran)
                what = f"timed run failed, {failed} of {ran} failed"
            case "interrupted":
                pending = _or_unknown(self.pending_left)
                what = f"timed run interrupted ({self.stop_reason}), {pending} pending"
            case "halted":
                what = f"timed run halted, {_changed(self.halt)}"
            case "missed":
                what = "timed run missed, never started in time"
            case "lost":
                what = "timed run lost, started and never recorded an end"
            case _:
                what = f"timed run ended ({self.outcome})"
        return what

    def lines(self) -> list[str]:
        out = [f"schedule: {self.id or '?'}"]
        if self.error:
            out.append(f"refused: {self.error}")
        if self.ran is not None:
            out.append(f"ran {self.ran}, failed {_or_unknown(self.failed)}")
        if self.stop_reason:
            out.append(f"stopped by: {self.stop_reason}")
        if self.pending_left is not None:
            out.append(f"pending afterwards: {self.pending_left}")
        if self.halt:
            out += self.halt.describe().splitlines()
        return out

    def to_json(self) -> dict[str, Any]:
        fields = {
            "id": self.id,
            "outcome": self.outcome,
            "error": self.error,
            "stop_reason": self.stop_reason,
            "ran": self.ran,
            "failed": self.failed,
            "pending_left": self.pending_left,
            "halt": self.halt.to_json() if self.halt else None,
        }
        return {**self.unknown, **{k: v for k, v in fields.items() if v is not None}}

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> ScheduleEnded:
        halt = _halt(record.get("halt"))
        known = ["id", "outcome", "error", "stop_reason", "ran", "failed", "pending_left"]
        return cls(
            id=_str(record, "id"),
            outcome=_str(record, "outcome"),
            error=_str(record, "error"),
            stop_reason=_str(record, "stop_reason"),
            ran=_int(record, "ran"),
            failed=_int(record, "failed"),
            pending_left=_int(record, "pending_left"),
            halt=halt,
            # A halt this scut cannot read stays in `unknown`, as written.
            unknown=_unknown(record, [*known, "halt"] if halt else known),
        )


def _or_unknown(n: int | None) -> str:
    return "?" if n is None else str(n)


@dataclass(frozen=True, slots=True)
class UnknownDetail:
    """The detail of a kind this scut has no type for (a newer scut wrote it, or
    ``scut alerts test``'s made-up one): shown as its JSON, one line per field."""

    record: dict[str, Any] = dataclasses.field(default_factory=dict)

    def what(self) -> str:
        return "an alert of a kind this scut does not know"

    def lines(self) -> list[str]:
        return [f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in self.record.items()]

    def to_json(self) -> dict[str, Any]:
        return self.record

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> UnknownDetail:
        return cls(record)


Detail = CampaignFinished | ArrayFinished | CampaignHalted | ScheduleEnded | UnknownDetail


def _schedule(outcome: str) -> Callable[[dict[str, Any]], Detail]:
    """A `ScheduleEnded` reader that takes the outcome from the kind when the
    record lacks one (``schedule.missed`` -> ``missed``)."""
    return lambda record: ScheduleEnded.from_json({"outcome": outcome, **record})


@dataclass(frozen=True, slots=True)
class Kind:
    """One row of `CATALOGUE`."""

    #: The usual severity; an emitter may raise it (`campaign.finished` with failures).
    severity: Severity
    #: Reads a stored ``detail`` object into this kind's detail type.
    parse: Callable[[dict[str, Any]], Detail]
    #: What an alert of this kind means, for someone who has not seen one before.
    #: ``agent_help.md``'s table says exactly this; a test holds it to that.
    means: str


#: Every kind of alert: the one place a kind is described.  ``scut alerts kinds``
#: prints it, and ``scut alerts show`` adds a kind's `Kind.means` to an alert.
CATALOGUE: dict[str, Kind] = {
    "campaign.finished": Kind(
        severity=Severity.INFO,
        parse=CampaignFinished.from_json,
        means="nothing is `pending` or `submitted` any more",
    ),
    "array.finished": Kind(
        severity=Severity.INFO,
        parse=ArrayFinished.from_json,
        means="every task of one Slurm array has finished; `detail` counts failures "
        "per node (`failed_by_host`)",
    ),
    "campaign.halted": Kind(
        severity=Severity.ERROR,
        parse=CampaignHalted.from_json,
        means="a dependency changed under a running campaign",
    ),
    "schedule.done": Kind(
        severity=Severity.INFO,
        parse=_schedule("done"),
        means="a timed local run finished cleanly",
    ),
    "schedule.failed": Kind(
        severity=Severity.ERROR,
        parse=_schedule("failed"),
        means="a timed local run ran and tasks failed, or it refused to start "
        "(see its `detail.error`)",
    ),
    "schedule.interrupted": Kind(
        severity=Severity.WARNING,
        parse=_schedule("interrupted"),
        means="a timed local run was cut off by `--until` or a signal; "
        "its tasks are `pending` again",
    ),
    "schedule.halted": Kind(
        severity=Severity.ERROR,
        parse=_schedule("halted"),
        means="a timed local run was stopped by a dependency change",
    ),
    "schedule.missed": Kind(
        severity=Severity.WARNING,
        parse=_schedule("missed"),
        means="a timed local run started too late and was skipped, or its timer never fired",
    ),
    "schedule.lost": Kind(
        severity=Severity.ERROR,
        parse=_schedule("lost"),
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
    #: What this kind of alert says (the counts, the schedule, ...); its type is
    #: the kind's (`CATALOGUE`), and `subject` and a push's body come from it.
    detail: Detail
    campaign: CampaignRef | None = None
    acked_at: str | None = None
    #: Emitted while its campaign was muted (`mute`): recorded, never pushed.
    muted: bool = False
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
        what = self.detail.what()
        if self.campaign:
            what = f"{self.campaign.experiment_name}#{self.campaign.version}: {what}"
        elif isinstance(self.detail, ScheduleEnded) and self.detail.id:
            # Only a schedule outlives its campaign's tasks.json; it has a name of its own.
            what = f"{self.detail.id}: {what}"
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
            "detail": self.detail.to_json(),
        }
        if self.campaign:
            out["campaign"] = dataclasses.asdict(self.campaign)
        if self.acked_at:
            out["acked_at"] = self.acked_at
        if self.muted:
            out["muted"] = True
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
        kind = CATALOGUE.get(record["kind"])
        parse = kind.parse if kind else UnknownDetail.from_json
        return cls(
            id=record["id"],
            key=record["key"],
            kind=record["kind"],
            severity=Severity.from_label(record["severity"]),
            at=record["at"],
            host=record["host"],
            detail=parse(record["detail"]),
            campaign=CampaignRef(**campaign) if campaign else None,
            acked_at=record.get("acked_at"),
            muted=record.get("muted") is True,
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
        id=alert_id(key),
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

    if alert.muted:
        return alert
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
# muting a campaign
# --------------------------------------------------------------------------

#: In the campaign's directory, beside its tasks.json: the campaign is muted.
MUTE_FILE = "MUTED.json"


def mute_path(tasks_path: Path) -> Path:
    return tasks_path.parent / MUTE_FILE


def is_muted(tasks_path: Path) -> bool:
    """Whether the campaign of `tasks_path` is muted; an unreadable directory is not."""
    try:
        return mute_path(tasks_path).exists()
    except OSError:
        return False


def mute(tasks_path: Path) -> bool:
    """Mute the campaign of `tasks_path`.  -> whether it was not muted before.

    Muting is a property of the campaign, not of one command, so that it
    holds for everything that may alert about it: the runs on the nodes, a
    local or timed run, and a later ``scut submit``.  Its alerts are still
    recorded (and listed by ``scut alerts``); they are not pushed, not shown by
    the banner, and Slurm sends no job mail for arrays submitted while muted.
    A file in the campaign's directory, so that a node sees it with one stat,
    it goes when the campaign does, and ``ls`` shows it.
    """
    path = mute_path(tasks_path)
    was_muted = path.exists()
    record = {"at": clock.iso(clock.now()), "host": socket.gethostname()}
    tmp = path.with_name(f".{MUTE_FILE}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return not was_muted


def unmute(tasks_path: Path) -> bool:
    """Unmute the campaign of `tasks_path`.  -> whether it was muted.

    Alerts emitted while it was muted stay unpushed: unmuting is about what
    happens next, not a backlog of pushes about the past.
    """
    path = mute_path(tasks_path)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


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
    if (store_dir() / f"{alert_id(key)}.json").exists():
        # The common case on a draining campaign; spare the store the write.
        return None
    return emit(
        "campaign.halted",
        key=key,
        detail=CampaignHalted(record),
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
    Muted alerts are not shown (``scut alerts`` lists them); a muted ``info``
    one is acknowledged all the same, so that it does not linger there.
    """
    check_schedules()
    retry_pushes()
    pending = unacknowledged()
    news = [a for a in pending if a.severity <= Severity.INFO]
    serious = [a for a in pending if a.severity >= Severity.WARNING and not a.muted]
    lines = [f"scut: {a.subject}" for a in news if not a.muted]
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
    tasks_path: Path, array_job_id: str, runs: list[FinishedRun | None], total: int
) -> Alert | None:
    """``array.finished``, from the tally tickets of the array's tasks (`scut.tally`);
    None in `runs` is a ticket that could not be read.

    Emitted on the node, by the array's last task, so it can be mailed at once.
    The failures are grouped by host: a node that fails everything sent to it
    shows up here, in the mail, rather than in the analysis weeks later.
    """
    from .tally import failures_by_host

    known = [r for r in runs if r is not None]
    failed = [r for r in known if r.exit_code != 0]
    positions = [r.position for r in known]
    try:
        campaign: CampaignRef | None = campaign_ref(tasks_path)
    except (OSError, json.JSONDecodeError, KeyError):
        campaign = None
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
            unreadable=len(runs) - len(known),
            look=f"scut status {tasks_path}; scut nodes {tasks_path}",
        ),
        campaign=campaign,
        severity=Severity.WARNING if failed or len(known) < len(runs) else Severity.INFO,
    )
