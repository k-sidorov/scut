"""`scut doctor`: what scut infers about this machine, in one pasteable report.

scut was tuned on one cluster (DelftBlue), and several of its choices rest on
that cluster's facts: which ``python3`` the wrapper runs under, which QOS the
submit quota comes from, how large an array may be.  On another cluster those
are the first things to check, and the person who can check them is often not
the person who will read the results.  So this command gathers them, and a
remote user can send back one output instead of answering questions one by one.

Design rules:

* **Read-only.**  It submits nothing and writes to no campaign; it only runs
  query commands (``sinfo``, ``sacctmgr show``, ``scontrol show``, ...).
* **Each command once, with a timeout.**  A login node's Slurm commands can
  hang when the controller is busy, and this command must never be the reason
  somebody asks what is polling the controller.  `machine.Machine` holds both.
* **Nothing it cannot find is an error.**  A missing command, a non-zero exit
  or a timeout makes that fact "unknown", with the reason; the rest of the
  report still prints.  A doctor that crashes on the machine it is meant to
  describe is no use.
* **No Slurm here, no Slurm questions**: without ``sbatch`` on PATH (see
  `scut.host`) only the local facts are reported.

The package: `machine` runs the commands, `queries` asks one question each
and says what it found (`Finding` s), `local` asks the same way about runs
without Slurm, and this module puts the answers together as a `Report`.  A
report is written out as JSON (its data, for scripts and agents) or as a
`scut.markup.Document` (for people), which any writer in `scut.writers` can
show; the terminal gets `writers.Terminal`.

The document is ordered for someone who will act on it, not for the queries:
first a to-do list of every remedy, then the findings in one section per
verdict (`queries.TIERS`: warnings first, what is fine last), then Slurm's
tables.  Within a section, findings keep the order the queries gave them, which
puts related facts (one account's limits, the end-of-job settings) together.
``--todo`` prints the to-do list alone.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta

from scut import host, limits
from scut._version import __version__
from scut.markup import Block, Bullets, Cell, Code, Document, Paragraph, Plain, Strong, Table
from scut.writers import Terminal

from .local import CgroupQuery, LoadQuery, MemoryQuery, ProcessorQuery, UserManagerQuery
from .machine import Machine
from .queries import (
    SINFO_QUERY,
    TIERS,
    ArraySizeQuery,
    AssociationsQuery,
    DefaultAccountQuery,
    EndOfJobQuery,
    Finding,
    HostQuery,
    LimitsQuery,
    Node,
    PartitionsQuery,
    Query,
    SacctQuery,
    TempDirsQuery,
    Verdict,
    WrapperQuery,
    parse_nodes,
)

__all__ = [
    "Finding",
    "Partition",
    "Report",
    "Verdict",
    "document",
    "examine",
    "main",
    "queries",
    "todo_document",
]


def queries() -> tuple[Query, ...]:
    """What the doctor asks, in the order the queries give their findings."""
    return (
        HostQuery(),
        WrapperQuery(),
        TempDirsQuery(),
        AssociationsQuery(),
        LimitsQuery(),
        ArraySizeQuery(),
        EndOfJobQuery(),
        DefaultAccountQuery(),
        PartitionsQuery(),
        SacctQuery(),
        ProcessorQuery(),
        MemoryQuery(),
        LoadQuery(),
        UserManagerQuery(),
        CgroupQuery(),
    )


@dataclass(frozen=True)
class Partition:
    """A set of nodes in a partition that share features: what ``sinfo``
    without ``-N`` would print as one row, built from the node listing."""

    name: str
    #: The partition a job that names none runs in (``sinfo`` marks it ``*``).
    default: bool
    #: How many nodes.
    nodes: int
    #: The time limit as Slurm printed it (``2-00:00:00``, ``infinite``).
    time_limit_text: str
    #: The same, as a duration; None for no limit, or one that does not parse.
    time_limit: timedelta | None
    #: Node features, selectable with ``--constraint`` (e.g. a CPU type).
    features: tuple[str, ...]
    #: The GPUs of the whole partition (`limits.Partition.gpus`), so the same
    #: on each of its rows; None if Slurm does not say.
    gpus: int | None = None

    @classmethod
    def of(cls, nodes: list[Node]) -> list[Partition]:
        """The node sets, in the order ``sinfo`` first listed each: a node
        counts towards every partition it is in."""
        counts = Counter(cls._one(n) for n in nodes)
        return [replace(p, nodes=count) for p, count in counts.items()]

    @classmethod
    def _one(cls, node: Node) -> Partition:
        minutes = limits.slurm_minutes(node.time_limit_text)
        return cls(
            name=node.partition,
            default=node.default,
            nodes=1,
            time_limit_text=node.time_limit_text,
            time_limit=timedelta(minutes=minutes) if minutes is not None else None,
            features=node.features,
        )

    def to_json(self) -> dict[str, object]:
        """As JSON: the duration in whole minutes, as ``time_limit_minutes`` is
        everywhere else in scut."""
        minutes = None if self.time_limit is None else int(self.time_limit.total_seconds()) // 60
        return {
            "name": self.name,
            "default": self.default,
            "nodes": self.nodes,
            "time_limit_text": self.time_limit_text,
            "time_limit_minutes": minutes,
            "features": list(self.features),
            **({} if self.gpus is None else {"gpus": self.gpus}),
        }


@dataclass(frozen=True)
class Report:
    """Everything `scut doctor` found."""

    scut_version: str
    findings: list[Finding]
    partitions: list[Partition] = field(default_factory=list)
    qos: list[limits.Qos] = field(default_factory=list)
    associations: list[limits.Association] = field(default_factory=list)
    account_limits: list[limits.AccountLimits] = field(default_factory=list)
    #: What each command printed, before parsing (`Machine.transcript`):
    #: for whoever has to make sense of a cluster scut was not tested on.
    raw: dict[str, object] = field(default_factory=dict)

    def tier(self, verdict: Verdict) -> list[Finding]:
        """The findings with this verdict, in the order the queries gave them."""
        return [f for f in self.findings if f.verdict == verdict]

    def todo(self) -> list[Finding]:
        """The findings that say what to do, most pressing verdict first; within
        a verdict, in the order the queries gave them."""
        return [f for verdict in TIERS for f in self.tier(verdict) if f.remedy]

    def to_json(self) -> dict[str, object]:
        return {
            "scut_version": self.scut_version,
            "findings": [asdict(f) for f in self.findings],
            "partitions": [p.to_json() for p in self.partitions],
            "qos": [asdict(q) for q in self.qos],
            "associations": [asdict(a) for a in self.associations],
            "account_limits": [asdict(a) for a in self.account_limits],
            "raw": self.raw,
        }


def examine(machine: Machine | None = None) -> Report:
    """Ask every query this machine can answer; never raises for something it
    could not find out."""
    machine = machine or Machine()
    slurm = host.has_slurm()
    asked = queries()
    findings = [f for q in asked if slurm or not q.needs_slurm for f in q(machine)]
    if not slurm:
        return Report(__version__, findings, raw=machine.transcript())
    # The tables, as Slurm printed them.  The queries have already run these
    # commands, and the machine remembers what they printed, so none runs again.
    user = machine.user
    return Report(
        __version__,
        findings,
        partitions=_partitions(machine),
        qos=limits.parse_qos(machine.run(limits.QOS_QUERY).text()),
        associations=limits.parse_associations(machine.run(limits.assoc_query(user)).text()),
        account_limits=limits.parse_account_limits(
            machine.run(limits.account_limits_query(user)).text()
        ),
        raw=machine.transcript(),
    )


def _partitions(machine: Machine) -> list[Partition]:
    """The node sets ``sinfo`` lists, with their partition's GPUs from
    ``scontrol``."""
    gpus = {
        p.name: p.gpus
        for p in limits.parse_partitions(machine.run(limits.partition_query(None)).text())
    }
    listed = Partition.of(parse_nodes(machine.run(SINFO_QUERY).text()))
    return [replace(p, gpus=gpus.get(p.name)) for p in listed]


def _table(title: str, command: str, header: list[str], rows: list[list[str]]) -> list[Block]:
    """A title naming the command the table came from, then the table; nothing
    if it has no rows."""
    if not rows:
        return []
    return [
        Paragraph.of(Strong(title), Plain(" ("), Code(command), Plain(")")),
        Table(
            tuple(Cell.of(Plain(h)) for h in header),
            tuple(tuple(Cell.of(Plain(c)) for c in row) for row in rows),
        ),
    ]


def _title(report: Report, what: str) -> Paragraph:
    return Paragraph.of(Strong("scut doctor"), Plain(f" (scut {report.scut_version}): {what}"))


def _todo(report: Report) -> list[Block]:
    """The to-do list, under its title; nothing if no finding asks for anything."""
    todo = report.todo()
    if not todo:
        return []
    return [Paragraph.of(Strong("To do")), Bullets(tuple(f.todo_item() for f in todo))]


def _tiers(report: Report) -> list[Block]:
    """A section per verdict that has findings, under its heading and count."""
    blocks: list[Block] = []
    for verdict in TIERS:
        if found := report.tier(verdict):
            blocks += [
                Paragraph.of(Strong(verdict.heading()), Plain(f" ({len(found)})")),
                Bullets(tuple(f.item() for f in found)),
            ]
    return blocks


def todo_document(report: Report) -> Document:
    """Only what to do (``scut doctor --todo``), or a line saying there is nothing."""
    todo = report.todo()
    if not todo:
        return Document((_title(report, "nothing to do on this machine"),))
    return Document(
        (_title(report, "what to do on this machine"), Bullets(tuple(f.todo_item() for f in todo)))
    )


def document(report: Report) -> Document:
    """The report for people: which paragraphs, lists and tables, in what order.
    How they look is the writer's."""
    # A column only where there is something to put in it.
    has_gpus = any(p.gpus for p in report.partitions)
    partitions = [
        [
            p.name,
            "yes" if p.default else "",
            str(p.nodes),
            p.time_limit_text,
            ", ".join(p.features),
            *([str(p.gpus or "")] if has_gpus else []),
        ]
        for p in report.partitions
    ]
    qos = [
        [q.name, q.flags, q.max_submit_pu, q.max_jobs_pu, q.max_tres_pu, q.max_wall]
        for q in report.qos
    ]
    associations = [[a.account, a.qos, a.default_qos] for a in report.associations]
    account_limits = [
        [a.account, a.max_jobs, a.max_submit, a.max_wall, a.max_tres_per_job]
        for a in report.account_limits
    ]
    return Document(
        (
            _title(report, "what scut infers about this machine"),
            *_todo(report),
            *_tiers(report),
            *_table(
                "Partitions",
                "sinfo",
                [
                    "partition",
                    "default",
                    "nodes",
                    "time limit",
                    "features",
                    *(["GPUs in partition"] if has_gpus else []),
                ],
                partitions,
            ),
            *_table(
                "QOS",
                "sacctmgr show qos",
                ["qos", "flags", "MaxSubmitPU", "MaxJobsPU", "MaxTRESPU", "MaxWall"],
                qos,
            ),
            *_table(
                "Your associations",
                "sacctmgr show assoc",
                ["account", "qos", "default qos"],
                associations,
            ),
            *_table(
                "Your account limits",
                "sacctmgr list user withassoc",
                ["account", "MaxJobs", "MaxSubmit", "MaxWall", "MaxTRESPerJob"],
                account_limits,
            ),
        )
    )


def main(*, json_out: bool, todo: bool = False) -> int:
    """Print the report, or with `todo` only its to-do list.  The exit code is
    0 whatever was found: the doctor reports, and a script reads the verdicts."""
    report = examine()
    if json_out and todo:
        data: dict[str, object] = {
            "scut_version": report.scut_version,
            "todo": [asdict(f) for f in report.todo()],
        }
        print(json.dumps(data, indent=2))
    elif json_out:
        print(json.dumps(report.to_json(), indent=2))
    else:
        print(Terminal()(todo_document(report) if todo else document(report)), end="")
    return 0
