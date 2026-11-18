"""One alert, as the store keeps it: `Alert` and its delivery record.

An `Alert` is a dataclass, not a ``TypedDict`` like ``tasks.json``'s records:
it has behaviour (its subject line is rendered from its kind and detail, and
severities compare), and it is read and written in exactly one place,
`Alert.from_json` and `Alert.to_json`.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

from .details import CampaignRef, Detail, ScheduleEnded, UnknownDetail
from .kinds import CATALOGUE, Severity

SUBJECT_MAX = 100


@dataclass(frozen=True, slots=True)
class DeliveryFailure:
    """Why an alert has not reached a channel yet; see `delivery.deliver`."""

    first: str
    last: str
    error: str
    #: Set once retrying stopped (`delivery.GIVE_UP_AFTER` after the alert).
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
    #: Channel name -> when it was pushed there (see `scut.alerts.delivery`).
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
