"""Which kind of machine this is: a Slurm cluster's, or your own.

Each kind gets one way of running tasks, and the other is refused before any
other logic runs:

* **No Slurm here** (no ``sbatch`` on PATH): every Slurm command would fail,
  so ``scut submit`` and ``scut nodes`` (without ``--sacct-file``) are refused
  up front, naming ``--local``.
* **Slurm here**: this is a shared login node, which is a bad place for local
  runs -- they compete with everyone's interactive work, and a smoke test is
  more faithful as a tiny campaign submitted to the queue anyway.  So
  ``scut submit --local`` and ``scut run`` are refused.

Neither changes what a command does once it is allowed; reading commands
(``plan``, ``status``, ``collect``, ``replay``, ...) are allowed everywhere.
There is deliberately no override: detection is ``sbatch`` on PATH, and
nothing else.

It also counts the physical cores a local run may use (`physical_cores`), so
``--jobs`` can be checked against them.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .config import Refusal

#: Where a refused command belongs; shared by the refusals and ``--help``.
ON_LOGIN_NODE = "run it on the cluster's login node"
ON_OWN_MACHINE = "run it on your own machine"

#: Where Linux describes each logical CPU's place in the machine.
CPU_SYSFS = Path("/sys/devices/system/cpu")


def has_slurm() -> bool:
    """Whether this machine can submit to Slurm: ``sbatch`` is on PATH."""
    return shutil.which("sbatch") is not None


def describe() -> str:
    """What scut takes this machine for, and so which way tasks run here."""
    if has_slurm():
        return (
            f"this machine has Slurm (`sbatch` at {shutil.which('sbatch') or 'sbatch'}): "
            f"tasks run through `scut submit`; local runs are refused here"
        )
    return (
        "this machine has no Slurm (no `sbatch` on PATH): tasks run here, through "
        "`scut submit --local`; Slurm commands are refused here"
    )


def refused_here(*, needs_slurm: bool) -> str | None:
    """A note for ``--help`` on a command that needs the other kind of machine,
    or None if it is allowed here."""
    if has_slurm() == needs_slurm:
        return None
    if needs_slurm:
        return f"refused here, no Slurm: {ON_LOGIN_NODE}"
    return f"refused here, a Slurm login node: {ON_OWN_MACHINE}"


def require_slurm(what: str, *, local_alternative: str | None = None) -> None:
    """Refuse `what` (a Slurm command) on a machine without Slurm."""
    if has_slurm():
        return
    raise Refusal(
        f"{what} needs Slurm, and this machine has none (no `sbatch` on PATH)",
        f"{ON_LOGIN_NODE}, or {local_alternative} here" if local_alternative else ON_LOGIN_NODE,
    )


def require_no_slurm(what: str) -> None:
    """Refuse `what` (a local run) on a machine with Slurm, i.e. a login node."""
    if not has_slurm():
        return
    raise Refusal(
        f"{what} runs tasks on this machine, which has Slurm (`sbatch` is on PATH): "
        f"a shared login node is no place for local runs",
        "to smoke-test, build the campaign over a tiny glob and `scut submit` it; "
        f"to run locally, build and {ON_OWN_MACHINE}",
    )


def physical_cores(sysfs: Path = CPU_SYSFS) -> int | None:
    """How many physical cores this process may run on, or None if that is
    unknown (no sysfs topology, not Linux).

    Hyperthreads count once: two tasks on the two threads of one core share its
    execution units, so each runs markedly slower than alone, and its time says
    as much about its neighbour as about itself.  The logical CPUs that share a
    core all list the same ``thread_siblings_list``, so the distinct lists are
    the cores.  Only the CPUs in this process's affinity mask are counted, so a
    ``taskset`` or a cgroup cpuset is respected.
    """
    try:
        cpus = os.sched_getaffinity(0)
        siblings = {
            (sysfs / f"cpu{cpu}" / "topology" / "thread_siblings_list").read_text().strip()
            for cpu in cpus
        }
    except (AttributeError, OSError):  # AttributeError: no sched_getaffinity off Linux
        return None
    return len(siblings) or None
