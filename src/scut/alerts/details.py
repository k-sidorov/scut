"""What each kind of alert says: its detail, typed, and how that reads.

Each kind's detail is a frozen dataclass with the same five methods:
`what` (the ``<what>`` in the subject ``<experiment>#<version>: <what>``),
`lines` (the body of a short push: desktop, webhooks), `occasion` and
`report` (the opening sentence and the rest of a mail, as `scut.markup`
blocks), and `to_json` (the stored ``detail`` object, which agents read, so
its format is a contract).  Code that shows an alert calls those methods and
never looks inside the JSON: what a field means is said once, by the class
that has it.

`from_json` reads records written by any scut, so every field has a
default: an older scut's record may lack one, and `test_alerts` renders
every kind from an empty detail.  Fields it does not know are kept in
`unknown` and written back, as for `Alert` itself.
"""

from __future__ import annotations

import dataclasses
import json
import signal
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from scut import clock
from scut.markup import Block, Cell, Code, Paragraph, Plain, Span, Table
from scut.model import FactorValue, HaltPoint, HaltRecord


@dataclass(frozen=True, slots=True)
class CampaignRef:
    """Which campaign an alert is about; see `campaign_ref`."""

    tasks_path: str
    experiment_name: str
    #: The numbered campaign directory's name.
    version: str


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


def _halt_report(halt: HaltRecord | None) -> list[Block]:
    """A halt record for a mail: where it was found, and a table of what changed."""
    if halt is None:
        return []
    when = "before running" if halt.when is HaltPoint.START else "after running"
    task = (Plain("task "), Code(halt.task)) if halt.task else (Code(str(halt.run_dir)),)
    found = Paragraph.of(
        Plain("Node "),
        Code(halt.node),
        Plain(f" found it {when} "),
        *task,
        Plain(f", on {clock.in_words(halt.at)}."),
    )
    rows = tuple(
        (
            Cell.of(Code(c.dependency)),
            Cell.of(Code(str(c.path))),
            Cell.of(Code(c.expected[:12])),
            Cell.of(Code(c.found[:12]) if c.found else Plain("nothing there")),
        )
        for c in halt.changed
    )
    header = tuple(Cell.of(Plain(h)) for h in ("Dependency", "Path", "Expected sha256", "Found"))
    return [found, Table(header, rows)] if rows else [found]


def _look(campaign: CampaignRef | None, why: str) -> list[Block]:
    """``To <why>, run `scut status <tasks.json>`.``, when there is a campaign to name."""
    if campaign is None:
        return []
    return [
        Paragraph.of(
            Plain(f"To {why}, run "), Code(f"scut status {campaign.tasks_path}"), Plain(".")
        )
    ]


def _value(value: FactorValue) -> str:
    """A factor's value as the config has it: ``true``, not ``True``."""
    return json.dumps(value) if isinstance(value, bool) else str(value)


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

    def occasion(self) -> tuple[Span, ...]:
        return (Plain("now that it has finished: nothing in it is pending or submitted any more"),)

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        total = "?" if self.tasks is None else str(self.tasks)
        rows = tuple(
            (Cell.of(Code(s)), Cell.of(Plain(str(n)))) for s, n in sorted(self.counts.items())
        )
        out: list[Block] = [Paragraph.of(Plain(f"Its {total} tasks ended as follows:"))]
        if rows:
            out.append(Table((Cell.of(Plain("Status")), Cell.of(Plain("Tasks"))), rows))
        if self.not_produced:
            out.append(
                Paragraph.of(
                    Plain(f"{self.not_produced} of the tasks that are "),
                    Code("done"),
                    Plain(" are missing products they declare."),
                )
            )
        return out + _look(campaign, "look at it")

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
class CampaignStarted:
    """``campaign.started``: the first task of the campaign to start running on a node.

    On Slurm a campaign's arrays may queue for hours, so this is how you tell a
    campaign that is being worked through from one that is still waiting its turn.
    """

    #: The array job the task belongs to.
    array_job_id: str | None = None
    #: The task's 1-based position in ``tasks.json``, and how many tasks there are.
    position: int | None = None
    total: int | None = None
    #: The node it started on.
    host: str | None = None
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    def what(self) -> str:
        return f"started, task {_or_unknown(self.position)} of {_or_unknown(self.total)} is running"

    def lines(self) -> list[str]:
        out = [f"first task: {_or_unknown(self.position)} of {_or_unknown(self.total)}"]
        out.append(f"array job: {self.array_job_id or '?'}")
        out.append(f"node: {self.host or '?'}")
        return out

    def occasion(self) -> tuple[Span, ...]:
        return (Plain("now that its first task has started running"),)

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        out: list[Block] = [
            Paragraph.of(
                Plain(
                    f"Slurm started its first task, task {_or_unknown(self.position)} of "
                    f"{_or_unknown(self.total)}, in array job {self.array_job_id or '?'}, on node "
                ),
                Code(self.host or "?"),
                Plain(". Until now the campaign was waiting in the queue."),
            )
        ]
        return out + _look(campaign, "see how far it has got")

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            "array_job_id": self.array_job_id,
            "position": self.position,
            "total": self.total,
            "host": self.host,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> CampaignStarted:
        return cls(
            array_job_id=_str(record, "array_job_id"),
            position=_int(record, "position"),
            total=_int(record, "total"),
            host=_str(record, "host"),
            unknown=_unknown(record, [f.name for f in dataclasses.fields(cls)]),
        )


@dataclass(frozen=True, slots=True)
class FailedRun:
    """One failed run of an array, as its task in ``tasks.json`` describes it."""

    #: The task's 1-based position in ``tasks.json``.
    position: int
    program: str
    #: The factor combination, name -> value.
    factors: dict[str, FactorValue]
    #: The input file (the task's ``file``).
    input: str

    def to_json(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "program": self.program,
            "factors": self.factors,
            "input": self.input,
        }

    @classmethod
    def from_json(cls, record: object) -> FailedRun | None:
        """None for a record this scut cannot read; the run is still in ``failed_run_dirs``."""
        if not isinstance(record, dict):
            return None
        factors = record.get("factors")
        position = _int(record, "position")
        if position is None or not isinstance(factors, dict):
            return None
        return cls(
            position=position,
            program=_str(record, "program") or "?",
            factors={
                str(k): v for k, v in factors.items() if isinstance(v, str | int | float | bool)
            },
            input=_str(record, "input") or "?",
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
    #: The same runs' tasks, for a mail to say which factors and inputs failed;
    #: empty when tasks.json could not be read, and in records before it existed.
    failed_runs: list[FailedRun] = dataclasses.field(default_factory=list)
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

    def occasion(self) -> tuple[Span, ...]:
        tasks = "? tasks" if self.tasks is None else f"{self.tasks} task" + "s" * (self.tasks != 1)
        return (Plain(f"after finishing Slurm array {self.array_job_id or '?'} ({tasks})"),)

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        out: list[Block] = []
        if self.failed_by_host:
            out.append(Paragraph.of(Plain("Failures per node:")))
            out.append(
                Table(
                    (Cell.of(Plain("Node")), Cell.of(Plain("Number of failures"))),
                    tuple(
                        (Cell.of(Code(h)), Cell.of(Plain(str(n))))
                        for h, n in self.failed_by_host.items()
                    ),
                )
            )
        if self.failed_runs:
            out += [Paragraph.of(Plain("Failed runs:")), _failed_runs_table(self.failed_runs)]
        elif self.failed_run_dirs:
            rows = tuple((Cell.of(Code(d)),) for d in self.failed_run_dirs)
            out += [
                Paragraph.of(Plain("Failed runs:")),
                Table((Cell.of(Plain("Run directory")),), rows),
            ]
        shown = len(self.failed_runs or self.failed_run_dirs)
        if self.failed and self.failed > shown:
            out.append(
                Paragraph.of(Plain(f"These are the first {shown} of {self.failed} failed runs."))
            )
        if self.unreadable:
            out.append(
                Paragraph.of(
                    Plain(f"{self.unreadable} of the tasks left a ticket that could not be read.")
                )
            )
        if campaign is not None:
            why = "investigate the failures" if self.failed or self.unreadable else "look at it"
            out += _look(campaign, why)
        elif self.look:
            out.append(Paragraph.of(Plain("To look further, run "), Code(self.look), Plain(".")))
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
        if self.failed_runs:
            out["failed_runs"] = [r.to_json() for r in self.failed_runs]
        if self.unreadable:
            out["unreadable"] = self.unreadable
        if self.look:
            out["look"] = self.look
        return out

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> ArrayFinished:
        span = record.get("span")
        dirs = record.get("failed_run_dirs")
        runs = record.get("failed_runs")
        read = [FailedRun.from_json(r) for r in runs] if isinstance(runs, list) else []
        return cls(
            array_job_id=_str(record, "array_job_id"),
            tasks=_int(record, "tasks"),
            failed=_int(record, "failed"),
            total=_int(record, "total"),
            span=(span[0], span[1]) if isinstance(span, list) and len(span) == 2 else None,
            failed_by_host=_counts(record.get("failed_by_host")),
            failed_run_dirs=[str(d) for d in dirs] if isinstance(dirs, list) else [],
            failed_runs=[r for r in read if r is not None],
            unreadable=_int(record, "unreadable") or 0,
            look=_str(record, "look"),
            unknown=_unknown(record, [f.name for f in dataclasses.fields(cls)]),
        )


def _failed_runs_table(runs: list[FailedRun]) -> Table:
    """One row per failed run: its program (if they differ), its factors, its input."""
    names = list(dict.fromkeys(name for r in runs for name in r.factors))
    programs = len({r.program for r in runs}) > 1
    header = [Cell.of(Plain("Program"))] if programs else []
    header += [Cell.of(Plain("Factor "), Code(n)) for n in names]
    header.append(Cell.of(Plain("Input")))
    rows = []
    for r in runs:
        row = [Cell.of(Code(r.program))] if programs else []
        row += [Cell.of(Code(_value(r.factors[n]))) if n in r.factors else Cell.of() for n in names]
        row.append(Cell.of(Code(r.input)))
        rows.append(tuple(row))
    return Table(tuple(header), tuple(rows))


@dataclass(frozen=True, slots=True)
class WrapperUnstarted:
    """``wrapper.unstarted``: the first run whose wrapper never started."""

    #: The interpreter that was to run the wrapper, as recorded at build.
    python: str | None = None
    #: Negative for a signal, as Python's ``subprocess`` gives it.
    exit_code: int | None = None
    run_dir: str | None = None
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    def what(self) -> str:
        return f"the wrapper never started ({self._how()})"

    def _how(self) -> str:
        if self.exit_code is None or self.exit_code >= 0:
            return f"exit code {_or_unknown(self.exit_code)}"
        try:
            return f"killed by {signal.Signals(-self.exit_code).name}"
        except ValueError:
            return f"killed by signal {-self.exit_code}"

    def lines(self) -> list[str]:
        return [
            f"interpreter: {self.python or '?'}",
            f"how it ended: {self._how()}",
            f"run: {self.run_dir or '?'}",
            "look: the job's log under the campaign's slurmlogs/; other tasks may fail alike",
        ]

    def occasion(self) -> tuple[Span, ...]:
        return (Plain("after a task's wrapper failed to start on a compute node"),)

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        out: list[Block] = [
            Paragraph.of(
                Plain("The interpreter "),
                Code(self.python or "?"),
                Plain(
                    f" did not run the wrapper there ({self._how()}), in {self.run_dir or '?'}. "
                    "It was built on a login node, and may not run on every node: every task "
                    "given to such a node fails the same way. Rebuild with a Python that does "
                    "run there."
                ),
            )
        ]
        return out + _look(campaign, "see how many tasks failed")

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            "python": self.python,
            "exit_code": self.exit_code,
            "run_dir": self.run_dir,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> WrapperUnstarted:
        return cls(
            python=_str(record, "python"),
            exit_code=_int(record, "exit_code"),
            run_dir=_str(record, "run_dir"),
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

    def occasion(self) -> tuple[Span, ...]:
        return (Plain(f"after it halted: {_changed(self.record)}"),)

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        return [*_halt_report(self.record), *_look(campaign, "see what to do next")]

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

    def occasion(self) -> tuple[Span, ...]:
        run = (Plain("the timed run "), Code(self.id)) if self.id else (Plain("a timed run"),)
        match self.outcome:
            case "done":
                how = "after", "finished"
            case "failed" if self.error:
                how = "after", "refused to start"
            case "failed":
                how = "after", "failed"
            case "interrupted":
                how = "after", f"was interrupted ({self.stop_reason or '?'})"
            case "halted":
                how = "after", f"was halted: {_changed(self.halt)}"
            case "missed":
                how = "because", "never started in time"
            case "lost":
                how = "because", "started and never recorded an end"
            case _:
                how = "after", f"ended ({self.outcome})"
        return (Plain(f"{how[0]} "), *run, Plain(f" {how[1]}"))

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        out: list[Block] = []
        if self.error:
            out.append(Paragraph.of(Plain(f"It refused to start: {self.error}")))
        if self.ran is not None:
            out.append(
                Paragraph.of(
                    Plain(f"It started {self.ran} tasks, and {_or_unknown(self.failed)} failed.")
                )
            )
        if self.pending_left is not None:
            out.append(Paragraph.of(Plain(f"{self.pending_left} tasks are pending afterwards.")))
        out += _halt_report(self.halt)
        return out + _look(campaign, "look at the campaign")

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


@dataclass(frozen=True, slots=True)
class OomRun:
    """A task that exited 0 although Slurm ended a step of its job ``OUT_OF_MEMORY``
    (`scut.slurm_steps`): what `PostprocessEnded` says of it."""

    #: Its 1-based place in ``tasks.json``.
    position: int
    slurm_job_id: str
    #: The ``oom_kill`` events its log reports; None if it has no such line.
    oom_kill_events: int | None = None

    def line(self) -> str:
        events = "" if self.oom_kill_events is None else f", {self.oom_kill_events} oom_kill events"
        return f"task {self.position} (job {self.slurm_job_id}{events})"

    def to_json(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "slurm_job_id": self.slurm_job_id,
            "oom_kill_events": self.oom_kill_events,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> OomRun | None:
        """None for a record that is not one (another scut's, or damaged)."""
        position, job = _int(record, "position"), _str(record, "slurm_job_id")
        if position is None or job is None:
            return None
        return cls(position, job, _int(record, "oom_kill_events"))


@dataclass(frozen=True, slots=True)
class PostprocessEnded:
    """``postprocess.*``: how one generation of the postprocess hook ended
    (`scut.postprocess`).  A hook that did not run has no alert."""

    #: finished or failed: the kind's last word.
    outcome: str | None = None
    generation: int | None = None
    #: The hook's exit code; None when a signal ended it.
    exit_code: int | None = None
    #: The signal that ended it (the time limit, ``scancel``), if one did.
    signal: int | None = None
    #: The generation's directory: what the hook wrote, and its stdout and stderr.
    directory: str | None = None
    #: What the hook saw of the campaign as a whole once it had ended: tasks that
    #: exited 0 with a step Slurm ended OUT_OF_MEMORY (#100).  The first
    #: `OOM_LISTED` of them; `oom_total` says how many there are.
    oom: list[OomRun] = dataclasses.field(default_factory=list)
    oom_total: int = 0
    unknown: dict[str, Any] = dataclasses.field(default_factory=dict)

    def _how(self) -> str:
        if self.signal is not None:
            return f"killed by signal {self.signal}"
        return f"exit code {_or_unknown(self.exit_code)}"

    def what(self) -> str:
        n = _or_unknown(self.generation)
        oom = f"; {_oom_what(self.oom_total)}" if self.oom_total else ""
        if self.outcome == "finished":
            return f"postprocess landed (generation {n}){oom}"
        if self.outcome == "failed":
            return f"postprocess failed (generation {n}, {self._how()}){oom}"
        return f"postprocess ended ({self.outcome}){oom}"

    def lines(self) -> list[str]:
        out = [f"generation: {_or_unknown(self.generation)}"]
        if self.outcome == "failed":
            out.append(f"failed: {self._how()}")
        if self.directory:
            out.append(f"directory: {self.directory}")
        if self.oom_total:
            out.append(_oom_what(self.oom_total))
            out += [f"  {r.line()}" for r in self.oom]
            if self.oom_total > len(self.oom):
                out.append(f"  ... and {self.oom_total - len(self.oom)} more")
        return out

    def occasion(self) -> tuple[Span, ...]:
        n = _or_unknown(self.generation)
        how = "finished" if self.outcome == "finished" else f"failed ({self._how()})"
        return (Plain(f"after the postprocess hook (generation {n}) {how}"),)

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        out: list[Block] = []
        if self.oom_total:
            listed = ", ".join(str(r.position) for r in self.oom)
            more = (
                ""
                if self.oom_total <= len(self.oom)
                else f" and {self.oom_total - len(self.oom)} more"
            )
            out.append(
                Paragraph.of(
                    Plain(f"{_oom_what(self.oom_total).capitalize()}: tasks {listed}{more}. "),
                    Plain(
                        "The OOM killer may have taken a child process of the program while "
                        "the program itself survived, so their results may be incomplete; "
                        "they are still "
                    ),
                    Code("done"),
                    Plain(", and whether they are usable is for you to decide."),
                )
            )
        if self.directory:
            what = "Its output, " if self.outcome == "finished" else "Its output so far, "
            out.append(
                Paragraph.of(
                    Plain(what + "stdout and stderr are in "),
                    Code(self.directory),
                    Plain("."),
                )
            )
        why = "look at it" if self.outcome == "finished" else "see what went wrong"
        return out + _look(campaign, why)

    def to_json(self) -> dict[str, Any]:
        fields = {
            "outcome": self.outcome,
            "generation": self.generation,
            "exit_code": self.exit_code,
            "signal": self.signal,
            "directory": self.directory,
        }
        out = {**self.unknown, **{k: v for k, v in fields.items() if v is not None}}
        if self.oom_total:
            out["oom"] = [r.to_json() for r in self.oom]
            out["oom_total"] = self.oom_total
        return out

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> PostprocessEnded:
        known = ["outcome", "generation", "exit_code", "signal", "directory", "oom", "oom_total"]
        raw = record.get("oom")
        runs = (
            [OomRun.from_json(r) for r in raw if isinstance(r, dict)]
            if isinstance(raw, list)
            else []
        )
        oom = [r for r in runs if r is not None]
        return cls(
            outcome=_str(record, "outcome"),
            generation=_int(record, "generation"),
            exit_code=_int(record, "exit_code"),
            signal=_int(record, "signal"),
            directory=_str(record, "directory"),
            oom=oom,
            oom_total=max(_int(record, "oom_total") or 0, len(oom)),
            unknown=_unknown(record, known),
        )


def _oom_what(total: int) -> str:
    return f"{total} task{'s' if total != 1 else ''} had OOM kills although they exited 0"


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

    def occasion(self) -> None:
        """None: the opening is the alert's subject, which a newer scut wrote."""
        return

    def report(self, campaign: CampaignRef | None) -> list[Block]:
        rows = tuple(
            (Cell.of(Code(k)), Cell.of(Code(json.dumps(v, ensure_ascii=False))))
            for k, v in self.record.items()
        )
        return [Table((Cell.of(Plain("Field")), Cell.of(Plain("Value"))), rows)] if rows else []

    def to_json(self) -> dict[str, Any]:
        return self.record

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> UnknownDetail:
        return cls(record)


Detail = (
    CampaignStarted
    | CampaignFinished
    | ArrayFinished
    | CampaignHalted
    | ScheduleEnded
    | PostprocessEnded
    | WrapperUnstarted
    | UnknownDetail
)
