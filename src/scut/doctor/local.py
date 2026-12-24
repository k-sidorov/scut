"""The doctor's queries for planning a local run, not for sizing Slurm jobs.

All are read-only, and each says nothing on a Slurm host, where runs are not
local.  The CPU count is for this process; load and memory describe the host,
not its future state or a guarantee that a task can use those resources.
"""

from __future__ import annotations

import os
from abc import abstractmethod
from pathlib import Path

from scut import host, systemd

from .machine import Answer, Failure, Machine, Timeout
from .queries import Finding, Query, Verdict

PROC = Path("/proc")
SYS = Path("/sys")


def _contents(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None


def _fields(text: str) -> dict[str, str]:
    fields = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    return fields


def _cores() -> int | None:
    return host.physical_cores(SYS / "devices/system/cpu")


def _fact(topic: str, value: str | None, note: str = "") -> Finding:
    return Finding(topic, value or "unknown", Verdict.INFO if value else Verdict.UNKNOWN, note)


def _processors(cores: int | None) -> Finding:
    try:
        affinity = os.sched_getaffinity(0)
    except OSError:
        affinity = set()
    names = set()
    for block in (_contents(PROC / "cpuinfo") or "").split("\n\n"):
        fields = _fields(block)
        cpu = fields.get("processor", "")
        if cpu.isdecimal() and int(cpu) in affinity and fields.get("model name"):
            names.add(fields["model name"])
    return Finding(
        "local CPU",
        f"{', '.join(sorted(names)) or 'unknown model'}; "
        f"logical CPUs: {len(affinity) or 'unknown'}; physical cores: {cores or 'unknown'}",
        Verdict.INFO if cores and affinity else Verdict.UNKNOWN,
        "Counts follow this process's affinity; --jobs above physical cores makes timings noisier.",
    )


def _memory() -> Finding:
    fields = _fields(_contents(PROC / "meminfo") or "")
    labels = {
        "MemTotal": "total",
        "MemAvailable": "available",
        "SwapTotal": "swap total",
        "SwapFree": "swap free",
    }
    values = [f"{label}: {fields.get(key, 'unknown')}" for key, label in labels.items()]
    return Finding(
        "host memory",
        "; ".join(values),
        Verdict.INFO if all(key in fields for key in labels) else Verdict.UNKNOWN,
    )


def _load(cores: int | None) -> list[Finding]:
    avgs = (_contents(PROC / "loadavg") or "").split()[:3]
    pressure = next(
        (
            line
            for line in (_contents(PROC / "pressure/cpu") or "").splitlines()
            if line.startswith("some ")
        ),
        "",
    )
    return [
        _fact(
            "host load snapshot",
            " / ".join(avgs) if len(avgs) == 3 else None,
            f"1, 5 and 15 minute load averages; physical cores available to this process: "
            f"{cores or 'unknown'}. Not a forecast for a scheduled run.",
        ),
        _fact(
            "host CPU pressure snapshot",
            pressure.removeprefix("some "),
            "CPU stall time for some tasks (PSI), when available.",
        ),
    ]


def _lingering(machine: Machine) -> Finding:
    argv = ["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"]
    match machine.run(argv):
        case Failure() | Timeout() as failed:
            return Finding("user lingering", "unknown", Verdict.UNKNOWN, failed.why())
        case Answer(stdout) if stdout.strip() == "no":
            return Finding(
                "user lingering",
                "disabled",
                Verdict.WARN,
                "User timers stop at logout.",
                f"if scheduled runs must survive logout, a human should run "
                f"`{systemd.enable_linger(machine.user)}` once",
            )
        case Answer(stdout):
            return _fact("user lingering", "enabled" if stdout.strip() == "yes" else None)


def _cgroup_fact(machine: Machine, topic: str, unit: str, file: str, note: str = "") -> Finding:
    """What `file` says in the cgroup of the systemd unit `unit`."""
    argv = ["systemctl", "show", unit, "--property=ControlGroup", "--value"]
    out = machine.run(argv)
    if not isinstance(out, Answer):
        return Finding(topic, "unknown", Verdict.UNKNOWN, out.why())
    path = Path(out.stdout.strip())
    if path.anchor != "/" or path == Path("/") or ".." in path.parts:
        return _fact(topic, None, note)
    value = _contents(SYS / "fs/cgroup" / path.relative_to("/") / file)
    return _fact(topic, "none" if value == "" else value, note)


class LocalQuery(Query):
    """A question about running here, so there is none to ask on a Slurm host."""

    needs_slurm = False

    def __call__(self, machine: Machine) -> list[Finding]:
        return [] if host.has_slurm() else self.local(machine)

    @abstractmethod
    def local(self, machine: Machine) -> list[Finding]:
        """The findings on a host without Slurm."""


class ProcessorQuery(LocalQuery):
    def local(self, machine: Machine) -> list[Finding]:
        return [_processors(_cores())]


class MemoryQuery(LocalQuery):
    def local(self, machine: Machine) -> list[Finding]:
        return [_memory()]


class LoadQuery(LocalQuery):
    def local(self, machine: Machine) -> list[Finding]:
        return _load(_cores())


class UserManagerQuery(LocalQuery):
    """What `scut submit --local --at` needs: the user manager, and lingering."""

    def local(self, machine: Machine) -> list[Finding]:
        # Query one harmless property; show-environment would include the user's
        # environment, and the doctor's JSON records the raw output of each command.
        out = machine.run(["systemctl", "--user", "show", "--property=Version", "--value"])
        if isinstance(out, Answer):
            manager = _fact("systemd user manager", "reachable")
        else:
            manager = Finding(
                "systemd user manager",
                "unknown",
                Verdict.UNKNOWN,
                out.why(),
                "check that this shell can reach the user manager before using --at",
            )
        return [manager, _lingering(machine)]


class CgroupQuery(LocalQuery):
    def local(self, machine: Machine) -> list[Finding]:
        uid = os.getuid()
        user_slice = f"user-{uid}.slice"
        return [
            _cgroup_fact(
                machine, "user manager controllers", f"user@{uid}.service", "cgroup.controllers"
            ),
            _cgroup_fact(
                machine,
                "user slice memory.max",
                user_slice,
                "memory.max",
                "Memory ceiling in bytes, or max for no ceiling at this slice.",
            ),
            _cgroup_fact(
                machine,
                "user slice cpu.max",
                user_slice,
                "cpu.max",
                "CPU quota and period in microseconds; max means no quota at this slice.",
            ),
        ]
