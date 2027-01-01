"""Which Slurm limits apply to a campaign's jobs, and where each comes from.

Slurm takes each limit from the **first** level of a hierarchy that defines it
(https://slurm.schedmd.com/resource_limits.html, "Hierarchy"): the partition's
QOS, then the job's QOS (the two swap when the job QOS has ``OverPartQOS``),
then the user's association for the account, then the partition.  It is not
the smallest of them: on DelftBlue the job QOS ``normal`` allows 10000
submitted jobs and the research account's association 1000, and 10000 is what
applies (campaigns of more than 10000 tasks have been submitted there).  A
partition's ``MaxTime`` is the exception: it caps the wall time whatever the
order, unless the job QOS has ``PartitionTimeLimit``.

Array tasks count one each toward these limits (job_array.html), which is why
``scut submit`` counts a pending array remainder as its whole range.

Everything here is parsing and resolving; the commands are run by the callers
(`scut.submit.slurm`, `scut.doctor`), each once.  What cannot be known is said
to be unknown, with the conservative choice made instead and named, so that a
``scut doctor`` report from a new site shows whether this reading fitted it.
"""

from __future__ import annotations

from dataclasses import dataclass

#: One row per QOS.  ``Flags`` holds ``OverPartQOS`` / ``PartitionTimeLimit``.
QOS_QUERY = [
    "sacctmgr",
    "show",
    "qos",
    "format=Name,Flags,MaxSubmitPU,MaxJobsPU,MaxTRESPU,MaxWall",
    "--parsable2",
    "--noheader",
]


def assoc_query(user: str) -> list[str]:
    """`user`'s associations: ``account|qos,qos|default qos``."""
    return [
        "sacctmgr",
        "show",
        "assoc",
        f"user={user}",
        "format=Account,QOS,DefaultQOS",
        "--parsable2",
        "--noheader",
    ]


def account_limits_query(user: str) -> list[str]:
    """`user`'s per-account limits: the command DelftBlue's docs give, but
    parsable.  Apart from `assoc_query`, so a site that rejects one of these
    fields loses only the limits."""
    return [
        "sacctmgr",
        "list",
        "user",
        user,
        "withassoc",
        "format=Account,MaxJobs,MaxSubmit,MaxWall,MaxTRESPerJob",
        "--parsable2",
        "--noheader",
    ]


def default_account_query(user: str) -> list[str]:
    """The account Slurm charges `user`'s jobs to when they name none."""
    return ["sacctmgr", "show", "user", user, "format=DefaultAccount", "--parsable2", "--noheader"]


def parse_default_account(text: str) -> str | None:
    first = next((line for line in text.splitlines() if line.strip()), "")
    return _fields(first, 1)[0] or None


#: The cluster's configuration: its limits on array size, and (for `scut doctor`)
#: what it does at a job's time limit.
CONFIG_QUERY = ["scontrol", "show", "config"]


def config_value(text: str, name: str) -> str | None:
    """The value of `name` in `CONFIG_QUERY`'s ``Key = value`` lines."""
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == name:
            return value.strip()
    return None


def parse_max_array_size(text: str) -> int | None:
    """``MaxArraySize``: an array may have at most this many tasks, since its
    indices run 0..MaxArraySize-1.  Slurm's default is 1001."""
    value = config_value(text, "MaxArraySize")
    return _count(value) if value is not None else None


def parse_max_array_tasks(text: str) -> int | None:
    """``SchedulerParameters=max_array_tasks=N``: a site's lower limit on the
    tasks in one array, below ``MaxArraySize``; None where it is not set."""
    params = config_value(text, "SchedulerParameters") or ""
    for param in params.split(","):
        name, _, value = param.partition("=")
        if name.strip() == "max_array_tasks":
            return _count(value)
    return None


@dataclass(frozen=True, slots=True)
class ArraySize:
    """How many tasks scut puts in one array, and what decided it."""

    value: int
    #: For the log: "[slurm] array_size", "scut's default", or the cluster
    #: limit that cut it ("MaxArraySize 1001").
    set_by: str


def array_size(configured: int | None, default: int, config_text: str) -> ArraySize:
    """The campaign's ``[slurm] array_size``, else `default`, cut to the
    cluster's limits: an array above either is rejected by sbatch, so it is
    cut, never refused.  (The quota cuts each batch further, in ``submit``.)"""
    size = (
        ArraySize(configured, "[slurm] array_size")
        if configured is not None
        else ArraySize(default, "scut's default")
    )
    for name, limit in (
        ("MaxArraySize", parse_max_array_size(config_text)),
        ("max_array_tasks", parse_max_array_tasks(config_text)),
    ):
        if limit is not None and limit < size.value:
            size = ArraySize(limit, f"the cluster's {name} {limit}, below {size.set_by}")
    return size


def partition_query(partition: str | None) -> list[str]:
    """``scontrol show partition``: one partition's, or (None) every one's."""
    return ["scontrol", "show", "partition", *([partition] if partition else [])]


def _fields(line: str, width: int) -> list[str]:
    """One ``--parsable2`` row, padded or cut to `width` fields.  Tolerates the
    trailing ``|`` of plain ``-p``, which is what people paste."""
    cells = [c.strip() for c in line.split("|")]
    return [*cells, *[""] * width][:width]


@dataclass(frozen=True)
class Qos:
    """One QOS's limits that bear on a campaign, as sacctmgr prints them."""

    name: str
    flags: str
    max_submit_pu: str
    max_jobs_pu: str
    max_tres_pu: str
    max_wall: str


@dataclass(frozen=True)
class Association:
    """An account the user may charge, and the QOS it allows."""

    account: str
    #: Comma-separated.
    qos: str
    default_qos: str


@dataclass(frozen=True)
class AccountLimits:
    """The limits one account's association puts on the user's jobs."""

    account: str
    #: How many may run at once.
    max_jobs: str
    #: How many may be pending or running at once.
    max_submit: str
    #: ``[D-]HH:MM:SS``.
    max_wall: str
    max_tres_per_job: str


@dataclass(frozen=True)
class Partition:
    """What `scontrol show partition` says about one partition."""

    name: str
    #: Its partition QOS; ``""`` for none (``N/A``).
    qos: str
    #: ``MaxTime``: caps every job's wall time; ``""`` for ``UNLIMITED``.
    max_time: str
    default: bool
    #: Who may run here, as Slurm prints it: comma-separated names, ``ALL``
    #: for anyone; a ``Deny*`` list is empty when none is set.
    allow_accounts: str = "ALL"
    deny_accounts: str = ""
    allow_qos: str = "ALL"
    deny_qos: str = ""
    allow_groups: str = "ALL"
    #: The GPUs of all its nodes, from ``gres/gpu=N`` in its ``TRES``; None if
    #: Slurm does not say.  scontrol's documentation does not describe the
    #: field, so only that entry is read, as printed on DelftBlue (2026-12-30);
    #: it needs ``gres/gpu`` in ``AccountingStorageTRES``, so no entry does not
    #: mean no GPUs.
    gpus: int | None = None

    def admits(self, associations: list[Association], groups: set[str]) -> bool:
        """Whether Slurm would run the user's jobs here: they are in an allowed
        group, and have an account the partition allows with a QOS it allows.

        Sites limit partitions this way to their owners (M3 has 17, most of
        them for one group), and a report about partitions nobody may use is
        noise.  Without associations to go by, it says yes: better a finding
        too many than one hidden on a guess.
        """
        # No groups (they could not be looked up) is not a reason to say no.
        if groups and not _admitted(groups, self.allow_groups, ""):
            return False
        if not associations:
            return True
        for a in associations:
            if not _admitted({a.account}, self.allow_accounts, self.deny_accounts):
                continue
            qos = {q for q in a.qos.split(",") if q} | ({a.default_qos} - {""})
            if not qos or _admitted(qos, self.allow_qos, self.deny_qos):
                return True
        return False


def _admitted(names: set[str], allow: str, deny: str) -> bool:
    """Whether any of `names` is in `allow` (``ALL``, or empty, for anyone)
    and not in `deny`."""
    allowed = names if allow in ("", "ALL") else names & set(allow.split(","))
    return bool(allowed - set(deny.split(",")))


def parse_qos(text: str) -> list[Qos]:
    return [Qos(*_fields(line, 6)) for line in text.splitlines() if line.strip()]


def parse_associations(text: str) -> list[Association]:
    return [Association(*_fields(line, 3)) for line in text.splitlines() if line.strip()]


def parse_account_limits(text: str) -> list[AccountLimits]:
    return [AccountLimits(*_fields(line, 5)) for line in text.splitlines() if line.strip()]


def parse_partitions(text: str) -> list[Partition]:
    """``key=value`` tokens, one partition per ``PartitionName=``."""
    found: list[dict[str, str]] = []
    for token in text.split():
        key, sep, value = token.partition("=")
        if not sep:
            continue
        if key == "PartitionName":
            found.append({})
        if found:
            found[-1][key] = value

    def unset(value: str) -> str:
        return "" if value in ("N/A", "UNLIMITED", "(null)") else value

    return [
        Partition(
            name=p.get("PartitionName", ""),
            qos=unset(p.get("QoS", "")),
            max_time=unset(p.get("MaxTime", "")),
            default=p.get("Default") == "YES",
            allow_accounts=p.get("AllowAccounts", "ALL"),
            deny_accounts=p.get("DenyAccounts", ""),
            allow_qos=p.get("AllowQos", "ALL"),
            deny_qos=p.get("DenyQos", ""),
            allow_groups=p.get("AllowGroups", "ALL"),
            gpus=_tres_gpus(p.get("TRES", "")),
        )
        for p in found
    ]


def _tres_gpus(tres: str) -> int | None:
    """``cpu=480,...,gres/gpu=40`` -> 40."""
    for entry in tres.split(","):
        name, _, count = entry.partition("=")
        if name == "gres/gpu":
            return _count(count)
    return None


def slurm_minutes(text: str) -> int | None:
    """A Slurm duration (``MM``, ``MM:SS``, ``HH:MM:SS``, ``D-HH[:MM[:SS]]``)
    in whole minutes; None for blank or ``UNLIMITED``."""
    text = text.strip()
    if not text or not text[0].isdigit():
        return None
    days, _, rest = text.rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    if days:  # D-HH, D-HH:MM, D-HH:MM:SS
        return int(days) * 24 * 60 + parts[0] * 60 + (parts[1] if len(parts) > 1 else 0)
    if len(parts) == 3:
        return parts[0] * 60 + parts[1]
    return parts[0]  # MM or MM:SS


def _count(text: str) -> int | None:
    return int(text) if text.strip().isdigit() else None


@dataclass(frozen=True)
class JobQos:
    """The QOS a job of the campaign will run under, as far as scut can tell."""

    #: None when it cannot be told; then `allowed` is what it may be.
    name: str | None
    #: Why this one: ``[slurm].qos``, ``the account's default QOS``, ...
    how: str
    #: The QOS the account allows that a job can use without a reservation.
    allowed: tuple[str, ...]
    #: The job QOS's flags (``DenyOnLimit``, ...); ``""`` if unknown.
    flags: str = ""


def _needs_reservation(qos: dict[str, Qos], name: str) -> bool:
    """A ``RequiresReservation`` QOS works only with ``--reservation``, which
    scut never passes: it is never a QOS scut infers (DelftBlue's
    ``reservation`` is one)."""
    row = qos.get(name)
    return row is not None and "RequiresReservation" in row.flags


def job_qos(
    associations: list[Association],
    account: str | None,
    configured: str | None,
    qos: dict[str, Qos],
) -> JobQos:
    """`configured` (``[slurm].qos``), else the account's default QOS, else its
    only allowed QOS, else ``normal`` if allowed; else unknown.

    Only `account`'s rows count: associations are per account, and two can
    allow different QOS.  Without an account (`scut doctor` with one) every
    row does.  The fall-back to ``normal`` is not in Slurm's documentation;
    it is what DelftBlue does (jobs with neither ``--qos`` nor a default QOS
    ran under ``normal``: sacct, 2026-11-03).
    """
    rows = [a for a in associations if account is None or a.account == account]
    allowed: list[str] = []
    for a in rows:
        allowed += [
            q for q in a.qos.split(",") if q and q not in allowed and not _needs_reservation(qos, q)
        ]

    def picked(name: str, how: str) -> JobQos:
        row = qos.get(name)
        return JobQos(name, how, tuple(allowed), row.flags if row else "")

    if configured:
        return picked(configured, "[slurm].qos")
    defaults = {a.default_qos for a in rows if a.default_qos}
    defaults = {d for d in defaults if not _needs_reservation(qos, d)}
    if len(defaults) == 1:
        return picked(defaults.pop(), "the account's default QOS")
    if len(allowed) == 1:
        return picked(allowed[0], "the only QOS the account allows")
    if "normal" in allowed:
        return picked("normal", "no default QOS; `normal`, which Slurm uses then")
    return JobQos(None, "unknown: no default QOS", tuple(allowed))


@dataclass(frozen=True)
class Limit:
    """One effective limit and the level of the hierarchy that set it."""

    #: As Slurm prints it (``10000``, ``5-00:00:00``); ``""`` if nothing sets one.
    shown: str
    #: For comparing: a count, or minutes for a wall time; None if unset.
    value: int | None
    #: Where it came from: ``job QOS normal``, ``association innovation``, ...
    level: str
    #: Lower levels that also define it and are overridden, ``level value``.
    overrides: tuple[str, ...] = ()

    def describe(self) -> str:
        if self.value is None:
            return "not limited by any level scut can see"
        text = f"{self.shown} from {self.level}"
        if self.overrides:
            text += f"; overrides {', '.join(self.overrides)}"
        return text


@dataclass(frozen=True)
class Level:
    """One level of the hierarchy, with the value it gives one limit."""

    name: str
    shown: str


def first_defined(levels: list[Level], parse: type[int] | None = None) -> Limit:
    """The first level that defines the limit, as Slurm takes it."""
    to_value = slurm_minutes if parse is None else _count
    defined = [lv for lv in levels if to_value(lv.shown) is not None]
    if not defined:
        return Limit("", None, "")
    first, rest = defined[0], defined[1:]
    return Limit(
        first.shown,
        to_value(first.shown),
        first.name,
        tuple(f"{lv.name} {lv.shown}" for lv in rest),
    )


@dataclass(frozen=True)
class Limits:
    """What applies to the campaign's jobs."""

    job_qos: JobQos
    #: Pending or running at once: ``scut submit``'s quota.
    submit: Limit
    #: Running at once.
    running: Limit
    wall: Limit


def _qos_level(qos: dict[str, Qos], job: JobQos, field: str, parse: type[int] | None) -> Level:
    """The job QOS's value for `field`; when the job QOS is unknown, the most
    conservative value among those the account allows, named as such."""
    if job.name is not None:
        row = qos.get(job.name)
        return Level(f"job QOS {job.name}", getattr(row, field) if row else "")
    to_value = slurm_minutes if parse is None else _count
    candidates = [
        (to_value(getattr(qos[q], field)), getattr(qos[q], field)) for q in job.allowed if q in qos
    ]
    defined = [(v, s) for v, s in candidates if v is not None]
    if not defined:
        return Level("job QOS (unknown)", "")
    shown = min(defined)[1]
    return Level(f"the most conservative QOS allowed ({', '.join(job.allowed)})", shown)


def resolve(
    qos_rows: list[Qos],
    associations: list[Association],
    account_limits: list[AccountLimits],
    partition: Partition | None,
    *,
    account: str | None,
    configured_qos: str | None,
) -> Limits:
    """Each limit from the first level of Slurm's hierarchy that defines it."""
    qos = {q.name: q for q in qos_rows}
    job = job_qos(associations, account, configured_qos, qos)
    part_qos = qos.get(partition.qos) if partition and partition.qos else None
    job_row = qos.get(job.name) if job.name else None
    over_part = job_row is not None and "OverPartQOS" in job_row.flags
    assoc = next(
        (a for a in account_limits if account is None or a.account == account),
        None,
    )
    if account is None and len(account_limits) > 1:
        assoc = None  # several accounts and none named: no one association applies

    def levels(field: str, assoc_field: str, parse: type[int] | None) -> list[Level]:
        found = [_qos_level(qos, job, field, parse)]
        if part_qos is not None:
            pq = Level(f"partition QOS {part_qos.name}", getattr(part_qos, field))
            found = [*found, pq] if over_part else [pq, *found]
        if assoc is not None:
            found.append(Level(f"association {assoc.account}", getattr(assoc, assoc_field)))
        return found

    submit = first_defined(levels("max_submit_pu", "max_submit", int), int)
    if submit.value is None and not associations:
        # Nothing says which QOS applies: the rule scut always had, the first
        # QOS that sets one, so a site without associations behaves as before.
        first = next((q for q in qos_rows if _count(q.max_submit_pu) is not None), None)
        if first is not None:
            submit = Limit(first.max_submit_pu, _count(first.max_submit_pu), FIRST_QOS)
    running = first_defined(levels("max_jobs_pu", "max_jobs", int), int)
    wall = first_defined(levels("max_wall", "max_wall", None))
    if partition is not None and partition.max_time:
        # MaxTime caps whatever the order, unless the QOS may exceed it.
        cap = slurm_minutes(partition.max_time)
        exempt = job_row is not None and "PartitionTimeLimit" in job_row.flags
        if cap is not None and not exempt and (wall.value is None or cap < wall.value):
            wall = Limit(
                partition.max_time,
                cap,
                f"partition {partition.name} MaxTime",
                (f"{wall.level} {wall.shown}",) if wall.value is not None else (),
            )
    return Limits(job, submit, running, wall)


#: The level named when nothing says which QOS applies (no associations).
FIRST_QOS = "the first QOS that sets one (nothing says which applies)"

#: Below this many running jobs an account turns a campaign of thousands into
#: a queue of days.  DelftBlue's innovation account (every NetID's default)
#: allows 1; its research accounts 64.
LOW_RUNNING = 16


def warnings(limits: Limits, account: str | None, time_limit_minutes: int | None) -> list[str]:
    """What the limits will do to a campaign: facts, and what to do instead.
    Never a refusal: a small campaign can still run."""
    who = f"account {account}" if account else "your jobs"
    found = []
    if "RequiresReservation" in limits.job_qos.flags:
        found.append(
            f"QOS {limits.job_qos.name} requires a reservation (--reservation), "
            f"which scut does not pass: sbatch will reject the jobs. Remove [slurm] qos, "
            f"or name a QOS that works without one"
        )
    if limits.running.value is not None and limits.running.value < LOW_RUNNING:
        n = limits.running.value
        found.append(
            f"{who} runs {n} task{'s' if n != 1 else ''} at a time "
            f"(MaxJobs {limits.running.shown} from {limits.running.level}): a large "
            f"campaign will take a long time. If this is a default or guest account, "
            f"request a project or research account and set [slurm] account to it "
            f"in this campaign's sweep.toml"
        )
    if (
        limits.wall.value is not None
        and time_limit_minutes is not None
        and time_limit_minutes > limits.wall.value
    ):
        # DenyOnLimit: a job over a QOS limit is rejected when submitted,
        # rather than left pending for ever.
        fate = (
            "sbatch will reject them (DenyOnLimit)"
            if "DenyOnLimit" in limits.job_qos.flags
            else "Slurm will not start them"
        )
        found.append(
            f"{who} allows jobs of at most {limits.wall.shown} ({limits.wall.level}), "
            f"but [resource_limits] time_limit_minutes is {time_limit_minutes}: {fate}. "
            f"Lower the time limit, or use an account that allows it"
        )
    return found
