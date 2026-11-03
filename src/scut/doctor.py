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

from scut import host, tasks
from scut._version import __version__
from scut.submit import slurm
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
class Qos:
    """One QOS and the limits of it that bear on a campaign."""

    name: str
    max_submit_pu: str
    max_jobs_pu: str
    max_tres_pu: str
    max_wall: str


@dataclass(frozen=True)
class Association:
    """An account the user may charge, and the QOS it allows."""

    account: str
    qos: str
    default_qos: str


@dataclass(frozen=True)
class Report:
    """Everything `scut doctor` found."""

    scut_version: str
    findings: list[Finding]
    partitions: list[Partition] = field(default_factory=list)
    qos: list[Qos] = field(default_factory=list)
    associations: list[Association] = field(default_factory=list)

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


def _quota(qos: list[Qos], assoc_text: str) -> Finding:
    """The quota as `scut submit` would read it for a config that names no
    QOS; the account is not known here, so every association counts."""
    applicable = slurm.applicable_qos(assoc_text, account=None, qos=None)
    projected = "\n".join(f"{q.name}|{q.max_submit_pu}" for q in qos)
    picked = slurm.choose_submit_quota(projected, applicable)
    if picked is None:
        return Finding(
            "submit quota",
            f"{FALLBACK_QUOTA} (fallback)",
            WARN,
            "no QOS sets MaxSubmitPU, so `scut submit` assumes the fallback",
        )
    note = f"from QOS `{picked.qos}`: {picked.how}"
    others = [q.name for q in qos if q.max_submit_pu and q.name != picked.qos]
    # Only a guess is worth a warning: a QOS sacctmgr says applies to you is not.
    guessed = picked.how == slurm.FIRST_QOS and bool(others)
    if guessed:
        note += f"; also set by {', '.join(others)}: set [slurm].qos to the one you use"
    return Finding("submit quota", str(picked.max_submit), WARN if guessed else OK, note)


def _max_array_size(config: Output) -> Finding:
    if config.text is None:
        return Finding("MaxArraySize", "unknown", UNKNOWN, config.why)
    for line in config.text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "MaxArraySize":
            try:
                size = int(value.strip())
            except ValueError:
                break
            # Array indices run 0..MaxArraySize-1, and scut numbers each array from 0.
            if size < CHUNK:
                return Finding(
                    "MaxArraySize",
                    str(size),
                    WARN,
                    f"scut submits arrays of up to {CHUNK}; Slurm will reject the larger ones",
                )
            return Finding("MaxArraySize", str(size), OK, f"scut's arrays are at most {CHUNK}")
    return Finding("MaxArraySize", "unknown", UNKNOWN, "not in `scontrol show config`")


def _sacct() -> Finding:
    out = run(["sacct", "-X", "-n", "-o", "JobID", "-S", "now-1days"])
    if out.text is None:
        return Finding("sacct", "no answer", WARN, f"{out.why}; `scut nodes` needs it")
    return Finding("sacct", "answers", OK)


def _slurm() -> Report:
    findings: list[Finding] = []

    user = getpass.getuser()
    assoc_out = run(slurm.assoc_query(user))
    associations = [Association(*row) for row in _rows(assoc_out.text or "", 3)]
    if assoc_out.text is None:
        findings.append(Finding("associations", "unknown", UNKNOWN, assoc_out.why))
    elif not associations:
        findings.append(Finding("associations", f"none for {user}", WARN, "see your HPC docs"))

    qos_out = run(
        [
            "sacctmgr",
            "show",
            "qos",
            "format=Name,MaxSubmitPU,MaxJobsPU,MaxTRESPU,MaxWall",
            "--parsable2",
            "--noheader",
        ]
    )
    qos = [Qos(*row) for row in _rows(qos_out.text or "", 5)]
    findings.append(
        _quota(qos, assoc_out.text or "")
        if qos_out.text is not None
        else Finding("submit quota", "unknown", UNKNOWN, qos_out.why)
    )

    findings.append(_max_array_size(run(["scontrol", "show", "config"])))

    sinfo = run(["sinfo", "-h", "-o", "%P|%D|%l|%f"])
    partitions = [Partition(*row) for row in _rows(sinfo.text or "", 4)]
    if sinfo.text is None:
        findings.append(Finding("partitions", "unknown", UNKNOWN, sinfo.why))

    findings.append(_sacct())
    return Report(__version__, findings, partitions, qos, associations)


def examine() -> Report:
    """Gather the report; never raises for something it could not find out."""
    local = [*_host(), *_wrapper(), _tmpdirs()]
    if not host.has_slurm():
        return Report(__version__, local)
    slurm = _slurm()
    return Report(
        __version__, local + slurm.findings, slurm.partitions, slurm.qos, slurm.associations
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
        ["qos", "MaxSubmitPU", "MaxJobsPU", "MaxTRESPU", "MaxWall"],
        [[q.name, q.max_submit_pu, q.max_jobs_pu, q.max_tres_pu, q.max_wall] for q in report.qos],
    )
    lines += _table(
        "Your associations (sacctmgr show assoc):",
        ["account", "qos", "default qos"],
        [[a.account, a.qos, a.default_qos] for a in report.associations],
    )
    return "\n".join(lines)


def main(*, json_out: bool) -> int:
    report = examine()
    print(json.dumps(report.to_json(), indent=2) if json_out else render(report))
    return 0
