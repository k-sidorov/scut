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
  somebody asks what is polling the controller.
* **Nothing it cannot find is an error.**  A missing command, a non-zero exit
  or a timeout makes that fact "unknown", with the reason; the rest of the
  report still prints.  A doctor that crashes on the machine it is meant to
  describe is no use.
* **No Slurm here, no Slurm questions**: without ``sbatch`` on PATH (see
  `scut.host`) only the local facts are reported.
"""

from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from scut import host, limits, tasks
from scut._version import __version__
from scut.submit.slurm import CHUNK, FALLBACK_QUOTA

#: Seconds any one command may take.  Generous for a busy controller, short
#: enough that a hung one does not hang the report.
TIMEOUT = 20

OK, WARN, INFO, UNKNOWN = "ok", "warn", "info", "unknown"


@dataclass(frozen=True)
class Output:
    """What one command printed, or why there is nothing."""

    #: Its stdout, or None if it could not be run, failed, or timed out.
    text: str | None
    #: Why `text` is None; empty when it is not.
    why: str = ""


def run(argv: list[str]) -> Output:
    """Run one query command; never raises."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=TIMEOUT)
    except FileNotFoundError:
        return Output(None, f"`{argv[0]}` not found")
    except subprocess.TimeoutExpired:
        return Output(None, f"`{argv[0]}` did not answer within {TIMEOUT} s")
    except OSError as e:
        return Output(None, f"`{argv[0]}` could not be run: {e}")
    if r.returncode != 0:
        first = (r.stderr.strip().splitlines() or ["no message"])[0]
        return Output(None, f"`{argv[0]}` exited {r.returncode}: {first}")
    return Output(r.stdout)


@dataclass(frozen=True)
class Finding:
    """One fact scut relies on, and whether it looks right for scut."""

    #: What was looked at.
    topic: str
    #: What was found, as text; "unknown" if it could not be found out.
    value: str
    #: `OK`, `WARN` (scut may misbehave here), `INFO` (worth knowing) or `UNKNOWN`.
    verdict: str
    #: Why the verdict, or what to do; may be empty.
    note: str = ""


@dataclass(frozen=True)
class Partition:
    """One ``sinfo`` row: a set of nodes in a partition that share features."""

    #: The partition; ``*`` marks the default one, as ``sinfo`` prints it.
    name: str
    nodes: str
    time_limit: str
    #: Node features, selectable with ``--constraint`` (e.g. a CPU type).
    features: str


@dataclass(frozen=True)
class Report:
    """Everything `scut doctor` found."""

    scut_version: str
    findings: list[Finding]
    partitions: list[Partition] = field(default_factory=list)
    qos: list[limits.Qos] = field(default_factory=list)
    associations: list[limits.Association] = field(default_factory=list)
    account_limits: list[limits.AccountLimits] = field(default_factory=list)

    def to_json(self) -> dict[str, object]:
        return asdict(self)


def _rows(text: str, width: int) -> list[list[str]]:
    """``|``-separated rows, padded or cut to `width` fields, blank lines skipped."""
    rows = []
    for line in text.splitlines():
        if line.strip():
            cells = [c.strip() for c in line.split("|")]
            rows.append((cells + [""] * width)[:width])
    return rows


def _host() -> list[Finding]:
    sbatch = shutil.which("sbatch")
    if not host.has_slurm() or sbatch is None:
        return [
            Finding("host", "no Slurm (no `sbatch` on PATH)", INFO, "tasks run here, via --local")
        ]
    found = [Finding("host", f"Slurm: sbatch at {sbatch}", INFO, "tasks run via `scut submit`")]
    out = run(["sbatch", "--version"])
    found.append(
        Finding("slurm version", out.text.strip(), INFO)
        if out.text
        else Finding("slurm version", "unknown", UNKNOWN, out.why)
    )
    return found


def _wrapper() -> list[Finding]:
    floor = ".".join(map(str, tasks.WRAPPER_FLOOR))
    python = tasks._system_python3()  # what `scut build` would pick
    version = tasks.python_version(python, timeout=TIMEOUT)
    shown = ".".join(map(str, version))
    if not version:
        py = Finding("wrapper python3", python, UNKNOWN, "could not run it to ask its version")
    elif version < tasks.WRAPPER_FLOOR:
        py = Finding(
            "wrapper python3",
            f"{python} (Python {shown})",
            WARN,
            f"below the wrapper's floor {floor}: `scut build` will refuse; "
            f"put a newer python3 first on PATH (e.g. `module load python`)",
        )
    else:
        py = Finding(
            "wrapper python3",
            f"{python} (Python {shown})",
            OK,
            f"floor {floor}; compute nodes must have this python3 too"
            if host.has_slurm()
            else f"floor {floor}",
        )
    wrap = Path(tasks.__file__).with_name("wrap.py").resolve()
    try:
        in_home = wrap.is_relative_to(Path.home().resolve())
    except (OSError, RuntimeError):  # no home directory to resolve
        in_home = False
    where = Finding(
        "wrap.py",
        str(wrap),
        OK if in_home else INFO,
        "under $HOME"
        if in_home
        else "not under $HOME: compute nodes must be able to read this path",
    )
    return [py, where]


def _tmpdirs() -> Finding:
    shown = ", ".join(f"{v}={os.environ.get(v, '(unset)')}" for v in ("TMPDIR", "TEMPDIR"))
    return Finding("temporary dirs", shown, INFO, "as seen here; a job may get its own")


def _accounts(
    associations: list[limits.Association], found: list[limits.AccountLimits]
) -> list[str]:
    names: list[str] = []
    for name in [a.account for a in associations] + [lim.account for lim in found]:
        if name and name not in names:
            names.append(name)
    return names


def _limits(
    qos: list[limits.Qos],
    associations: list[limits.Association],
    account_limits: list[limits.AccountLimits],
    partition: limits.Partition | None,
) -> list[Finding]:
    """What `scut submit` would read for a config that names no QOS, in the
    default partition: per account, since each has its own QOS and limits;
    without an account suffix when there is at most one."""
    names = _accounts(associations, account_limits)
    if len(names) <= 1:
        return _limits_for(qos, associations, account_limits, partition, account=None, suffix="")
    found: list[Finding] = []
    for name in names:
        found += _limits_for(
            qos, associations, account_limits, partition, account=name, suffix=f" ({name})"
        )
    return found


def _limits_for(
    qos: list[limits.Qos],
    associations: list[limits.Association],
    account_limits: list[limits.AccountLimits],
    partition: limits.Partition | None,
    *,
    account: str | None,
    suffix: str,
) -> list[Finding]:
    got = limits.resolve(
        qos, associations, account_limits, partition, account=account, configured_qos=None
    )
    job = got.job_qos
    where = f"job QOS {job.name}: {job.how}" if job.name else f"job QOS {job.how}"
    if job.flags:
        where += f" (flags {job.flags})"
    if partition is not None:
        where += f"; partition {partition.name}"

    # Which level set each number, so a report from a new site shows whether
    # scut's reading of its hierarchy was the right one.
    sub = got.submit
    if sub.value is None:
        submit = Finding(
            f"submit quota{suffix}",
            f"{FALLBACK_QUOTA} (fallback)",
            WARN,
            f"no level sets MaxSubmitPU/MaxSubmit, so `scut submit` assumes the fallback; {where}",
        )
    else:
        guessed = job.name is None or sub.level == limits.FIRST_QOS
        note = f"{sub.describe()}; {where}"
        if guessed:
            note += "; set [slurm] qos to the one your jobs use"
        submit = Finding(f"submit quota{suffix}", sub.shown, WARN if guessed else OK, note)

    run_ = got.running
    slow = run_.value is not None and run_.value < limits.LOW_RUNNING
    running = Finding(
        f"running at once{suffix}",
        run_.shown or "unlimited",
        WARN if slow else INFO,
        "; ".join(limits.warnings(got, account, None)) if slow else run_.describe(),
    )

    wall_note = got.wall.describe()
    if "DenyOnLimit" in job.flags:
        wall_note += "; a job asking for more is rejected at submit (DenyOnLimit)"
    wall = Finding(f"max wall time{suffix}", got.wall.shown or "unlimited", INFO, wall_note)
    return [submit, running, wall]


def _max_array_size(config: Output) -> Finding:
    if config.text is None:
        return Finding(
            "MaxArraySize", "unknown", UNKNOWN, f"{config.why}; scut caps arrays at {CHUNK}"
        )
    size = limits.parse_max_array_size(config.text)
    if size is None:
        return Finding("MaxArraySize", "unknown", UNKNOWN, "not in `scontrol show config`")
    if size < CHUNK:
        return Finding("MaxArraySize", str(size), INFO, f"scut caps its arrays at {size}")
    return Finding("MaxArraySize", str(size), OK, f"scut's arrays are at most {CHUNK}")


def _default_account(user: str) -> Finding:
    out = run(limits.default_account_query(user))
    account = limits.parse_default_account(out.text or "")
    if account is None:
        return Finding("default account", "unknown", UNKNOWN, out.why or "none set")
    return Finding(
        "default account",
        account,
        INFO,
        "what a config without [slurm] account is charged to",
    )


def _sacct() -> Finding:
    out = run(["sacct", "-X", "-n", "-o", "JobID", "-S", "now-1days"])
    if out.text is None:
        return Finding("sacct", "no answer", WARN, f"{out.why}; `scut nodes` needs it")
    return Finding("sacct", "answers", OK)


def _slurm() -> Report:
    findings: list[Finding] = []

    user = getpass.getuser()
    assoc_out = run(limits.assoc_query(user))
    associations = limits.parse_associations(assoc_out.text or "")
    if assoc_out.text is None:
        findings.append(Finding("associations", "unknown", UNKNOWN, assoc_out.why))
    elif not associations:
        findings.append(Finding("associations", f"none for {user}", WARN, "see your HPC docs"))

    qos_out = run(limits.QOS_QUERY)
    qos = limits.parse_qos(qos_out.text or "")
    # The per-account limits (MaxJobs, MaxSubmit, ...), as the DelftBlue docs
    # show them; empty where the site sets none, or rejects the query.
    account_limits = limits.parse_account_limits(run(limits.account_limits_query(user)).text or "")
    # Every partition, once; the default one is where a config without a
    # partition would run, and the one the limits are read for.
    part_out = run(limits.partition_query(None))
    partition = next((p for p in limits.parse_partitions(part_out.text or "") if p.default), None)
    if qos_out.text is not None:
        findings += _limits(qos, associations, account_limits, partition)
    else:
        findings.append(Finding("submit quota", "unknown", UNKNOWN, qos_out.why))

    findings.append(_max_array_size(run(limits.CONFIG_QUERY)))
    findings.append(_default_account(user))

    sinfo = run(["sinfo", "-h", "-o", "%P|%D|%l|%f"])
    partitions = [Partition(*row) for row in _rows(sinfo.text or "", 4)]
    if sinfo.text is None:
        findings.append(Finding("partitions", "unknown", UNKNOWN, sinfo.why))

    findings.append(_sacct())
    return Report(__version__, findings, partitions, qos, associations, account_limits)


def examine() -> Report:
    """Gather the report; never raises for something it could not find out."""
    local = [*_host(), *_wrapper(), _tmpdirs()]
    if not host.has_slurm():
        return Report(__version__, local)
    found = _slurm()
    return Report(
        __version__,
        local + found.findings,
        found.partitions,
        found.qos,
        found.associations,
        found.account_limits,
    )


def _table(title: str, header: list[str], rows: list[list[str]]) -> list[str]:
    if not rows:
        return []
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    return [
        "",
        title,
        *(
            "  " + "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip()
            for r in [header, *rows]
        ),
    ]


def render(report: Report) -> str:
    """The report as text, for a terminal or an email."""
    lines = [f"scut doctor (scut {report.scut_version}): what scut infers about this machine", ""]
    width = max(len(f.topic) for f in report.findings)
    for f in report.findings:
        lines.append(f"[{f.verdict:<7}] {f.topic.ljust(width)}  {f.value}")
        if f.note:
            lines.append(f"{'':10}{'':{width}}  {f.note}")
    lines += _table(
        "Partitions (sinfo):",
        ["partition", "nodes", "time limit", "features"],
        [[p.name, p.nodes, p.time_limit, p.features] for p in report.partitions],
    )
    lines += _table(
        "QOS (sacctmgr show qos):",
        ["qos", "flags", "MaxSubmitPU", "MaxJobsPU", "MaxTRESPU", "MaxWall"],
        [
            [q.name, q.flags, q.max_submit_pu, q.max_jobs_pu, q.max_tres_pu, q.max_wall]
            for q in report.qos
        ],
    )
    lines += _table(
        "Your associations (sacctmgr show assoc):",
        ["account", "qos", "default qos"],
        [[a.account, a.qos, a.default_qos] for a in report.associations],
    )
    lines += _table(
        "Your account limits (sacctmgr list user withassoc):",
        ["account", "MaxJobs", "MaxSubmit", "MaxWall", "MaxTRESPerJob"],
        [
            [a.account, a.max_jobs, a.max_submit, a.max_wall, a.max_tres_per_job]
            for a in report.account_limits
        ],
    )
    return "\n".join(lines)


def main(*, json_out: bool) -> int:
    report = examine()
    print(json.dumps(report.to_json(), indent=2) if json_out else render(report))
    return 0
