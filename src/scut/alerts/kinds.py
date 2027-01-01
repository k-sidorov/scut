"""The catalogue of alert kinds, and how much each matters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from .details import (
    ArrayFinished,
    CampaignFinished,
    CampaignHalted,
    CampaignStarted,
    Detail,
    PostprocessEnded,
    ScheduleEnded,
    WrapperUnstarted,
)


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


def _schedule(outcome: str) -> Callable[[dict[str, Any]], Detail]:
    """A `ScheduleEnded` reader that takes the outcome from the kind when the
    record lacks one (``schedule.missed`` -> ``missed``)."""
    return lambda record: ScheduleEnded.from_json({"outcome": outcome, **record})


def _postprocess(outcome: str) -> Callable[[dict[str, Any]], Detail]:
    """A `PostprocessEnded` reader that takes the outcome from the kind."""
    return lambda record: PostprocessEnded.from_json({"outcome": outcome, **record})


@dataclass(frozen=True, slots=True)
class Kind:
    """One row of `CATALOGUE`."""

    #: The usual severity; an emitter may raise it (`campaign.finished` with failures).
    severity: Severity
    #: Reads a stored ``detail`` object into this kind's detail type.
    parse: Callable[[dict[str, Any]], Detail]
    #: What an alert of this kind means, for someone who has not seen one before.
    #: The alerts chapter of agent-help tabulates exactly this; a test holds it to that.
    means: str


#: Every kind of alert: the one place a kind is described.  ``scut alerts kinds``
#: prints it, and ``scut alerts show`` adds a kind's `Kind.means` to an alert.
CATALOGUE: dict[str, Kind] = {
    "campaign.started": Kind(
        severity=Severity.INFO,
        parse=CampaignStarted.from_json,
        means="the first task of a Slurm campaign has started running on a node",
    ),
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
    "wrapper.unstarted": Kind(
        severity=Severity.ERROR,
        parse=WrapperUnstarted.from_json,
        means="a task's wrapper never started on its node (the interpreter recorded at build "
        "does not run there); sent once per campaign and interpreter",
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
    "postprocess.finished": Kind(
        severity=Severity.INFO,
        parse=_postprocess("finished"),
        means="the postprocess hook succeeded; its output is in `detail.directory`; "
        "`detail.oom` lists tasks that exited 0 although Slurm ended a step of their job "
        "`OUT_OF_MEMORY` (then it is a warning, and a hook with no command sends it only for that)",
    ),
    "postprocess.failed": Kind(
        severity=Severity.ERROR,
        parse=_postprocess("failed"),
        means="the postprocess hook exited nonzero or was killed (the time limit, `scancel`); "
        "see `detail.directory`; `detail.oom` is as for `postprocess.finished`",
    ),
}
