"""What `scut doctor` asks the machine: one `Query` per question, each a list of `Finding` s.

A query runs the commands it needs through a `Machine` (which runs each once,
however many queries ask), reads what they printed, and says what it found
and whether that looks right for scut.  It never raises for something it
cannot find out: a command that fails or hangs makes its facts `UNKNOWN`,
with the reason.  The queries are independent of each other and of the
report; `scut.doctor` decides which to ask and puts their findings together.
"""

from __future__ import annotations

import math
import os
import shutil
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import ClassVar

from scut import host, limits, tasks
from scut.markup import Badge, Paragraph, Plain, Strong, Tone
from scut.submit.slurm import CHUNK, FALLBACK_QUOTA

from .machine import TIMEOUT, Answer, Failure, Machine, Timeout, Unanswered


class Verdict(StrEnum):
    """Whether a fact looks right for scut.  A `StrEnum`, so ``--json`` shows its value."""

    OK = "ok"
    #: scut may misbehave here.
    WARN = "warn"
    #: Worth knowing; neither right nor wrong.
    INFO = "info"
    #: Could not be found out.
    UNKNOWN = "unknown"

    def tone(self) -> Tone:
        """How a writer should set it apart."""
        match self:
            case Verdict.OK:
                return Tone.GOOD
            case Verdict.WARN:
                return Tone.WARNING
            case Verdict.INFO:
                return Tone.NEUTRAL
            case Verdict.UNKNOWN:
                return Tone.MUTED

    def heading(self) -> str:
        """The title of the report's section for findings with this verdict."""
        match self:
            case Verdict.OK:
                return "Looks right"
            case Verdict.WARN:
                return "Needs a look"
            case Verdict.INFO:
                return "Worth knowing"
            case Verdict.UNKNOWN:
                return "Could not find out"


#: The verdicts in the order the report shows them: what may make scut
#: misbehave first, then what it could not check, and what is fine last, so
#: that a long report starts with what its reader has to act on.
TIERS = (Verdict.WARN, Verdict.UNKNOWN, Verdict.INFO, Verdict.OK)


@dataclass(frozen=True)
class Finding:
    """One fact scut relies on, and whether it looks right for scut."""

    #: What was looked at.
    topic: str
    #: What was found, as text; "unknown" if it could not be found out.
    value: str
    verdict: Verdict
    #: Why the verdict, or what the value means for scut; may be empty.
    note: str = ""
    #: What to do about it; empty when nothing needs doing.
    remedy: str = ""

    def item(self) -> tuple[Paragraph, ...]:
        """The finding as a list item: the verdict, topic and value, then its note.

        Its remedy is not here but in the report's to-do list (`todo_item`),
        so that what to do is in one place rather than spread over the findings.
        """
        found = Paragraph.of(
            Badge(self.verdict.value, self.verdict.tone()),
            Plain(" "),
            Strong(self.topic),
            Plain(f": {self.value}"),
        )
        return (found, Paragraph.of(Plain(self.note))) if self.note else (found,)

    def todo_item(self) -> tuple[Paragraph, ...]:
        """The finding's remedy as an item of the to-do list, named by its topic."""
        return (Paragraph.of(Strong(self.topic), Plain(f": {self.remedy}")),)


class Query(ABC):
    """One question about the machine; calling it asks, and says what was found."""

    #: Whether it asks Slurm, and so is not asked where there is none.
    needs_slurm: ClassVar[bool] = True

    @abstractmethod
    def __call__(self, machine: Machine) -> list[Finding]: ...

    @staticmethod
    def rows(text: str, width: int) -> list[list[str]]:
        """``|``-separated rows, padded or cut to `width` fields, blank lines skipped."""
        rows = []
        for line in text.splitlines():
            if line.strip():
                cells = [c.strip() for c in line.split("|")]
                rows.append((cells + [""] * width)[:width])
        return rows


class HostQuery(Query):
    """Slurm or not, and which Slurm."""

    needs_slurm = False

    def __call__(self, machine: Machine) -> list[Finding]:
        sbatch = shutil.which("sbatch")
        if not host.has_slurm() or sbatch is None:
            return [
                Finding(
                    "host",
                    "no Slurm (no `sbatch` on PATH)",
                    Verdict.INFO,
                    "tasks run here, via --local",
                )
            ]
        found = [
            Finding(
                "host", f"Slurm: sbatch at {sbatch}", Verdict.INFO, "tasks run via `scut submit`"
            )
        ]
        match machine.run(["sbatch", "--version"]):
            case Answer(stdout):
                found.append(Finding("slurm version", stdout.strip(), Verdict.INFO))
            case Failure() | Timeout() as failed:
                found.append(Finding("slurm version", "unknown", Verdict.UNKNOWN, failed.why()))
        return found


class WrapperQuery(Query):
    """The ``python3`` the wrapper will run under, and where ``wrap.py`` lives.

    The version is asked by `tasks.python_version`, as ``scut build`` asks it,
    not through the machine: what matters is that both get the same answer.
    """

    needs_slurm = False

    def __call__(self, machine: Machine) -> list[Finding]:
        return [self._python(), self._wrap_py()]

    def _python(self) -> Finding:
        floor = ".".join(map(str, tasks.WRAPPER_FLOOR))
        python = tasks._system_python3()  # what `scut build` would pick
        version = tasks.python_version(python, timeout=TIMEOUT)
        shown = ".".join(map(str, version))
        if not version:
            return Finding(
                "wrapper python3", python, Verdict.UNKNOWN, "could not run it to ask its version"
            )
        if version < tasks.WRAPPER_FLOOR:
            return Finding(
                "wrapper python3",
                f"{python} (Python {shown})",
                Verdict.WARN,
                f"below the wrapper's floor {floor}: `scut build` will refuse",
                "put a newer python3 first on PATH (e.g. `module load python`)",
            )
        return Finding(
            "wrapper python3",
            f"{python} (Python {shown})",
            Verdict.OK,
            f"floor {floor}; compute nodes must have this python3 too"
            if host.has_slurm()
            else f"floor {floor}",
        )

    def _wrap_py(self) -> Finding:
        # Shown as installed, not resolved: on M3, /projects/<id> is a link to
        # /fs04/<id>, and the path people know (and set UV_TOOL_DIR to) is the
        # first.  Resolved only to tell whether it is under $HOME.
        wrap = Path(tasks.__file__).with_name("wrap.py").absolute()
        try:
            in_home = wrap.resolve().is_relative_to(Path.home().resolve())
        except (OSError, RuntimeError):  # no home directory to resolve
            in_home = False
        if in_home:
            return Finding("wrap.py", str(wrap), Verdict.OK, "under $HOME")
        if not host.has_slurm():  # it runs here, and nowhere else
            return Finding("wrap.py", str(wrap), Verdict.INFO, "not under $HOME")
        return Finding(
            "wrap.py",
            str(wrap),
            Verdict.INFO,
            "not under $HOME, which compute nodes are sure to see",
            "check that compute nodes can read this path",
        )


class TempDirsQuery(Query):
    needs_slurm = False

    def __call__(self, machine: Machine) -> list[Finding]:
        shown = ", ".join(f"{v}={os.environ.get(v, '(unset)')}" for v in ("TMPDIR", "TEMPDIR"))
        return [
            Finding("temporary dirs", shown, Verdict.INFO, "as seen here; a job may get its own")
        ]


class AssociationsQuery(Query):
    """Whether the user has any association (account) at all."""

    def __call__(self, machine: Machine) -> list[Finding]:
        match machine.run(limits.assoc_query(machine.user)):
            case Failure() | Timeout() as failed:
                return [Finding("associations", "unknown", Verdict.UNKNOWN, failed.why())]
            case Answer(stdout) if not limits.parse_associations(stdout):
                return [
                    Finding(
                        "associations",
                        f"none for {machine.user}",
                        Verdict.WARN,
                        "Slurm knows no account you may submit to",
                        "see your HPC docs, or ask its support, which account to use",
                    )
                ]
            case Answer():
                return []


class LimitsQuery(Query):
    """What `scut submit` would read for a config that names no QOS, in the
    default partition: per account, since each has its own QOS and limits;
    without an account suffix when there is at most one."""

    def __call__(self, machine: Machine) -> list[Finding]:
        qos_out = machine.run(limits.QOS_QUERY)
        if not isinstance(qos_out, Answer):
            return [Finding("submit quota", "unknown", Verdict.UNKNOWN, qos_out.why())]
        qos = limits.parse_qos(qos_out.stdout)
        user = machine.user
        associations = limits.parse_associations(machine.run(limits.assoc_query(user)).text())
        # The per-account limits (MaxJobs, MaxSubmit, ...), as the DelftBlue docs
        # show them; empty where the site sets none, or rejects the query.
        account_limits = limits.parse_account_limits(
            machine.run(limits.account_limits_query(user)).text()
        )
        # The default partition is where a config without one would run.
        partition = next(
            (
                p
                for p in limits.parse_partitions(machine.run(limits.partition_query(None)).text())
                if p.default
            ),
            None,
        )
        # Where a campaign that names no account is charged; a slow account
        # matters most when it is this one.
        default = limits.parse_default_account(
            machine.run(limits.default_account_query(user)).text()
        )
        resolved = Resolved(qos, associations, account_limits, partition, default)
        names = resolved.accounts()
        if len(names) <= 1:
            return resolved.findings(account=None, suffix="")
        found: list[Finding] = []
        for name in names:
            found += resolved.findings(account=name, suffix=f" ({name})")
        return found


@dataclass(frozen=True)
class Resolved:
    """Slurm's tables, parsed, from which each account's limits are resolved."""

    qos: list[limits.Qos]
    associations: list[limits.Association]
    account_limits: list[limits.AccountLimits]
    partition: limits.Partition | None
    #: The user's ``DefaultAccount``, if Slurm said.
    default_account: str | None = None

    def accounts(self) -> list[str]:
        names: list[str] = []
        for name in [a.account for a in self.associations] + [
            lim.account for lim in self.account_limits
        ]:
            if name and name not in names:
                names.append(name)
        return names

    def resolve(self, account: str | None) -> limits.Limits:
        return limits.resolve(
            self.qos,
            self.associations,
            self.account_limits,
            self.partition,
            account=account,
            configured_qos=None,
        )

    def faster(self, account: str | None) -> tuple[str, str] | None:
        """Another of the user's accounts that runs enough at once, with how
        many (``unlimited`` for none set); the one that runs most, if several."""
        others = [(name, self.resolve(name).running) for name in self.accounts() if name != account]
        enough = [
            (name, running)
            for name, running in others
            if running.value is None or running.value >= limits.LOW_RUNNING
        ]
        if not enough:
            return None
        # No limit (value None) runs the most.
        name, running = max(enough, key=lambda o: math.inf if o[1].value is None else o[1].value)
        return name, running.shown or "unlimited"

    def findings(self, *, account: str | None, suffix: str) -> list[Finding]:
        got = self.resolve(account)
        job = got.job_qos
        where = f"job QOS {job.name}: {job.how}" if job.name else f"job QOS {job.how}"
        if job.flags:
            where += f" (flags {job.flags})"
        if self.partition is not None:
            where += f"; partition {self.partition.name}"
        return [
            self._submit(got, where, suffix),
            self._running(got, account, suffix),
            self._wall(got, suffix),
        ]

    @staticmethod
    def _submit(got: limits.Limits, where: str, suffix: str) -> Finding:
        # Which level set each number, so a report from a new site shows
        # whether scut's reading of its hierarchy was the right one.
        sub = got.submit
        if sub.value is None:
            return Finding(
                f"submit quota{suffix}",
                f"{FALLBACK_QUOTA} (fallback)",
                Verdict.WARN,
                f"no level sets MaxSubmitPU/MaxSubmit, so `scut submit` assumes the "
                f"fallback; {where}",
            )
        if got.job_qos.name is None or sub.level == limits.FIRST_QOS:
            return Finding(
                f"submit quota{suffix}",
                sub.shown,
                Verdict.WARN,
                f"{sub.describe()}; {where}",
                "set [slurm] qos to the one your jobs use",
            )
        return Finding(f"submit quota{suffix}", sub.shown, Verdict.OK, f"{sub.describe()}; {where}")

    def _running(self, got: limits.Limits, account: str | None, suffix: str) -> Finding:
        """How many tasks run at once.  Too few is a problem of the campaigns
        charged to the account, not of the machine, so the finding says which
        campaigns those are: only the ones that name it, unless it is the
        default.  The remedy is per campaign (``[slurm] account`` in its
        sweep.toml), since scut has no per-user setting for it yet (#70)."""
        topic = f"running at once{suffix}"
        run_ = got.running
        if run_.value is None or run_.value >= limits.LOW_RUNNING:
            return Finding(topic, run_.shown or "unlimited", Verdict.INFO, run_.describe())
        n = run_.value
        slow = (
            f"MaxJobs {run_.describe()}: a campaign charged to it runs {n} "
            f"task{'s' if n != 1 else ''} at a time, and a large one takes a long time"
        )
        # One account and none named (account None) is the default too.
        is_default = account is None or account == self.default_account
        faster = self.faster(account)
        if faster is None:
            return Finding(
                topic,
                run_.shown,
                Verdict.WARN,
                slow,
                "request a project or research account (your HPC support says how), "
                "then set [slurm] account to it in each campaign's sweep.toml",
            )
        name, shown = faster
        if not is_default:
            return Finding(
                topic,
                run_.shown,
                Verdict.INFO,
                f"{slow}; only a campaign whose [slurm] account names it is charged to it",
            )
        return Finding(
            topic,
            run_.shown,
            Verdict.WARN,
            f"{slow}. It is your default account, which a campaign without [slurm] account "
            f"is charged to; {name} runs {shown} at a time. A campaign that sets "
            f"[slurm] account to {name} is not affected, and nothing else here needs changing",
            f'set [slurm] account = "{name}" in each campaign\'s sweep.toml '
            "(scut has no per-user setting for it yet: #70)",
        )

    @staticmethod
    def _wall(got: limits.Limits, suffix: str) -> Finding:
        note = got.wall.describe()
        if "DenyOnLimit" in got.job_qos.flags:
            note += "; a job asking for more is rejected at submit (DenyOnLimit)"
        return Finding(f"max wall time{suffix}", got.wall.shown or "unlimited", Verdict.INFO, note)


class ArraySizeQuery(Query):
    """The cluster's limits on array size, and what they leave of scut's
    default; a campaign's ``[slurm] array_size`` is cut to them the same way."""

    def __call__(self, machine: Machine) -> list[Finding]:
        config = machine.run(limits.CONFIG_QUERY)
        if not isinstance(config, Answer):
            return [
                Finding(
                    "MaxArraySize",
                    "unknown",
                    Verdict.UNKNOWN,
                    f"{config.why()}; scut's arrays are at most {CHUNK}",
                )
            ]
        size = limits.parse_max_array_size(config.stdout)
        if size is None:
            return [
                Finding("MaxArraySize", "unknown", Verdict.UNKNOWN, "not in `scontrol show config`")
            ]
        most = limits.parse_max_array_tasks(config.stdout)
        shown = f"{size}" + (f", max_array_tasks {most}" if most is not None else "")
        cut = limits.array_size(None, CHUNK, config.stdout)
        if cut.value < CHUNK:
            return [
                Finding(
                    "MaxArraySize", shown, Verdict.INFO, f"scut's arrays are at most {cut.value}"
                )
            ]
        return [
            Finding(
                "MaxArraySize",
                shown,
                Verdict.OK,
                f"scut's arrays are at most {CHUNK} by default; [slurm] array_size can raise "
                f"that to {min(n for n in (size, most) if n is not None)}",
            )
        ]


class DefaultAccountQuery(Query):
    def __call__(self, machine: Machine) -> list[Finding]:
        out = machine.run(limits.default_account_query(machine.user))
        account = limits.parse_default_account(out.text())
        if account is not None:
            return [
                Finding(
                    "default account",
                    account,
                    Verdict.INFO,
                    "what a config without [slurm] account is charged to",
                )
            ]
        why = out.why() if isinstance(out, Unanswered) else "none set"
        return [Finding("default account", "unknown", Verdict.UNKNOWN, why)]


#: Every node, once per partition it is in: node, partition, the partition's
#: time limit, the node's features.  One listing serves both the doctor's
#: partitions and the features ``scut nodes`` adds to each run, so each asks
#: ``sinfo`` once, and what one shows the other can be checked against.
SINFO_QUERY = ["sinfo", "-N", "-h", "-o", "%N|%P|%l|%f"]


@dataclass(frozen=True)
class Node:
    """One row of `SINFO_QUERY`: a node, in one of its partitions."""

    name: str
    partition: str
    #: Whether that partition is the default one (``sinfo`` marks it ``*``).
    default: bool
    #: The partition's time limit, as Slurm printed it (``2-00:00:00``, ``infinite``).
    time_limit_text: str
    #: The node's features, selectable with ``--constraint`` (e.g. a CPU type).
    features: tuple[str, ...]

    @classmethod
    def from_sinfo(cls, row: list[str]) -> Node:
        name, partition, time_limit, features = row
        return cls(
            name=name,
            partition=partition.removesuffix("*"),
            default=partition.endswith("*"),
            time_limit_text=time_limit,
            # sinfo prints "(null)" for a node without features.
            features=tuple(f for f in features.split(",") if f and f != "(null)"),
        )


def parse_nodes(text: str) -> list[Node]:
    """`SINFO_QUERY`'s output (or a saved copy of it), as nodes."""
    return [Node.from_sinfo(row) for row in Query.rows(text, 4) if row[0] and row[1]]


class PartitionsQuery(Query):
    """Whether ``sinfo`` answered, and which partitions mix kinds of node.

    The partitions themselves are a table of the report (`scut.doctor.Partition`),
    not findings.  A partition whose nodes differ in features (Monash M3's has
    Intel and AMD nodes) can time two arms, or two inputs, on different
    hardware, which is worth knowing before a campaign rather than from
    ``scut nodes`` after it.
    """

    def __call__(self, machine: Machine) -> list[Finding]:
        out = machine.run(SINFO_QUERY)
        if not isinstance(out, Answer):
            return [
                Finding(
                    "partitions",
                    "unknown",
                    Verdict.UNKNOWN,
                    f"{out.why()}; `scut nodes` will leave node features empty",
                )
            ]
        nodes = parse_nodes(out.stdout)
        closed = self._closed(machine)
        found = []
        # dict.fromkeys: distinct, in the order sinfo listed them.
        for name in dict.fromkeys(n.partition for n in nodes):
            kinds = list(dict.fromkeys(n.features for n in nodes if n.partition == name))
            if len(kinds) > 1 and name not in closed:
                found.append(self._mixed(name, kinds))
        return found

    @staticmethod
    def _closed(machine: Machine) -> set[str]:
        """The partitions Slurm would not run the user's jobs in (Monash M3
        has 17, most of them for one group).  Only those it says so about:
        one ``scontrol`` did not describe is kept."""
        partitions = limits.parse_partitions(machine.run(limits.partition_query(None)).text())
        associations = limits.parse_associations(
            machine.run(limits.assoc_query(machine.user)).text()
        )
        return {p.name for p in partitions if not p.admits(associations, set(machine.groups))}

    @staticmethod
    def _mixed(partition: str, kinds: list[tuple[str, ...]]) -> Finding:
        # A feature every node has (M3's "r9") tells no kind apart, and only
        # makes the kinds longer to read.
        common = set(kinds[0]).intersection(*kinds[1:])
        shown = "; ".join(",".join(f for f in k if f not in common) or "(none)" for k in kinds)
        also = f"; every kind also has {', '.join(sorted(common))}" if common else ""
        return Finding(
            f"node kinds ({partition})",
            f"{len(kinds)} feature sets: {shown}",
            Verdict.INFO,
            "a campaign in this partition may run on more than one kind of node; "
            f"`scut nodes` records which each run had{also}",
            "if you compare timings in this partition, set [slurm] constraint to a "
            "feature of one kind",
        )


class SacctQuery(Query):
    def __call__(self, machine: Machine) -> list[Finding]:
        out = machine.run(["sacct", "-X", "-n", "-o", "JobID", "-S", "now-1days"])
        if isinstance(out, Unanswered):
            return [
                Finding("sacct", "no answer", Verdict.WARN, f"{out.why()}; `scut nodes` needs it")
            ]
        return [Finding("sacct", "answers", Verdict.OK)]


def config_seconds(value: str) -> int | None:
    """A duration from `limits.CONFIG_QUERY` (``120 sec``, ``0 min``), in
    seconds; None for ``UNLIMITED`` or anything else."""
    number, _, unit = value.partition(" ")
    if not number.isdigit():
        return None
    match unit.strip():
        case "sec":
            return int(number)
        case "min":
            return int(number) * 60
        case _:
            return None


#: The largest share of a job's time limit that ``KillWait`` should be.  A run
#: killed at its limit holds its node for ``KillWait`` more, waiting to stop,
#: and its wrap-up must fit in it; with limits under five times ``KillWait``,
#: that wait is out of proportion to the work.  A fifth matches the 20% margin
#: the docs suggest for short runs (docs/slurm.rst, "At the time limit").
KILL_WAIT_SHARE = Fraction(1, 5)


def shortest_time_limit(kill_wait_seconds: int) -> int:
    """The shortest time limit, in whole minutes, of which ``KillWait`` is at
    most `KILL_WAIT_SHARE`; whole minutes, since Slurm counts limits in them
    (``sbatch --time`` rounds seconds up to the next minute), and at least one."""
    return max(1, math.ceil(kill_wait_seconds / KILL_WAIT_SHARE / 60))


class EndOfJobQuery(Query):
    """What Slurm does at a job's time limit, from the configuration the array
    size is read from, so no command runs for it (``slurm.conf``; how scut ends
    a run there is on the docs' Slurm page, "At the time limit").

    These were the first facts needed when runs died at the limit without an
    ``outcome.json`` (#57, #59): how long a run has between ``SIGTERM`` and
    ``SIGKILL``, and whether Slurm finds all its processes to kill.  From
    ``KillWait`` it also works out the shortest time limit worth giving a job
    (`shortest_time_limit`), which needs no campaign: the doctor is about the
    machine, and is run before there is one.
    """

    def __call__(self, machine: Machine) -> list[Finding]:
        config = machine.run(limits.CONFIG_QUERY)
        if not isinstance(config, Answer):
            return [Finding("end of a job", "unknown", Verdict.UNKNOWN, config.why())]
        text = config.stdout
        return [
            *self._kill_wait(limits.config_value(text, "KillWait")),
            self._proctrack(limits.config_value(text, "ProctrackType")),
            self._plain(
                "OverTimeLimit",
                limits.config_value(text, "OverTimeLimit"),
                "how long past its time limit a job may run before the SIGTERM",
            ),
            self._plain(
                "UnkillableStepTimeout",
                limits.config_value(text, "UnkillableStepTimeout"),
                "a step still alive this long after SIGKILL is unkillable, and its node is drained",
            ),
            self._plain(
                "JobRequeue",
                limits.config_value(text, "JobRequeue"),
                "1: a batch job may be requeued by default (submitit's checkpointing "
                "relies on it); 0: only one submitted with --requeue",
            ),
            self._preemption(
                limits.config_value(text, "PreemptType"),
                limits.config_value(text, "PreemptMode"),
            ),
        ]

    @staticmethod
    def _kill_wait(value: str | None) -> list[Finding]:
        """``KillWait``, and the shortest time limit it leaves sensible."""
        if value is None:
            return [_not_in_config("KillWait")]
        seconds = config_seconds(value)
        found = Finding(
            "KillWait",
            f"{seconds} s" if seconds is not None else value,
            Verdict.INFO,
            "from SIGTERM at the time limit to SIGKILL: the time a run has to stop its "
            "program and write outcome.json",
        )
        if seconds is None:
            return [found]
        share = f"{KILL_WAIT_SHARE.numerator}/{KILL_WAIT_SHARE.denominator}"
        return [
            found,
            Finding(
                "shortest time limit",
                f"{shortest_time_limit(seconds)} min",
                Verdict.INFO,
                f"the shortest time_limit_minutes of which KillWait is at most {share}; "
                "a job's limit is whole minutes (seconds round up), so even one asking "
                "for seconds holds its node for a minute",
            ),
        ]

    @staticmethod
    def _proctrack(value: str | None) -> Finding:
        if value is None:
            return _not_in_config("ProctrackType")
        match value:
            case "proctrack/cgroup":
                return Finding(
                    "ProctrackType",
                    value,
                    Verdict.OK,
                    "a step's processes are tracked by cgroup, so none escapes the kill",
                )
            case "proctrack/pgid":
                # scut starts each run's wrapper in a process group of its own
                # (`submit.slurm.run_one`), so that it can signal all of it.
                return Finding(
                    "ProctrackType",
                    value,
                    Verdict.WARN,
                    "Slurm tracks a step by its process group, and scut starts each run in "
                    "a group of its own: a run may outlive its job",
                    "tell the maintainers (scut doctor --json), since scut was not built for this",
                )
            case _:
                return Finding(
                    "ProctrackType",
                    value,
                    Verdict.INFO,
                    "a process that leaves its step (daemonises) may escape the kill",
                )

    @staticmethod
    def _plain(key: str, value: str | None, note: str) -> Finding:
        if value is None:
            return _not_in_config(key)
        return Finding(key, value, Verdict.INFO, note)

    @staticmethod
    def _preemption(kind: str | None, mode: str | None) -> Finding:
        if kind is None and mode is None:
            return _not_in_config("PreemptType")
        shown = f"{kind or '(null)'}, mode {mode or '(null)'}"
        if kind in (None, "(null)", "preempt/none") or (mode or "").startswith("OFF"):
            return Finding("preemption", shown, Verdict.OK, "no job is preempted")
        return Finding(
            "preemption",
            shown,
            Verdict.INFO,
            "a run may be stopped before its limit to make room for another job: "
            "cancelled, requeued or suspended, as the mode says",
        )


def _not_in_config(key: str) -> Finding:
    return Finding(key, "unknown", Verdict.UNKNOWN, "not in `scontrol show config`")
