"""Archiving run directories for a hand-over, with progress.

The hand-over of a suspicious run (or an arm, or a hard instance) is
``tar czf dump.tgz <rundir>``; this is that, for the tasks `scut view` shows,
so that filtering first and archiving after composes (`ArchiveJob.for_tasks`).

Why `tarfile` in a thread and not the ``tar`` command: progress.  `tarfile.add`
calls its ``filter`` once per member, so a count of members is exact and free,
where ``tar`` has only ``--checkpoint``, which is GNU's, and its output would
have to be parsed.  It is also an argv-less, shell-less way of writing the
file, like the rest of scut.

What it costs, because HPC staff look at login nodes: the compression runs in
the viewer's own process, on the machine the viewer runs on, for as long as
the archive takes, at one core and zlib level 6 (the default, 9, is several
times slower for a few percent).  The counting pass before it only lists
directories (``os.walk`` reads file types from the directory entries, no
``stat`` per file), which on Lustre or GPFS is the cheap half of the metadata
traffic that archiving a campaign of small files cannot avoid.

Nothing here touches a campaign: run directories and ``tasks.json`` are only
read, and the archive is a new file, created exclusively, so one that exists is
never overwritten and a cancelled one is removed.
"""

from __future__ import annotations

import getpass
import os
import tarfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from scut.clock import now
from scut.config import ScutError
from scut.model import Task

#: How often progress is reported at most: the screen redraws no faster than this
#: is worth, and each report waits for the UI thread.
REPORT_EVERY_S = 0.2

#: Never archived.  A pickle runs code when it is loaded, so whoever unpacks a
#: hand-over must not be handed one (submitit leaves some beside its logs, and
#: a program may leave its own); and what is in one is not what an analysis reads.
PICKLE_SUFFIXES = (".pkl", ".pickle")

#: zlib's default is 6; `tarfile`'s own default is 9, which costs several times
#: the CPU of 6 on a node other people use, for a few percent of size.
COMPRESS_LEVEL = 6


class Cancelled(Exception):  # noqa: N818 -- a signal, not an error: the caller asked for it
    """The archive was cancelled; the partial file is already removed."""


@dataclass(frozen=True, slots=True)
class ArchiveJob:
    """What to archive: the run directories of some tasks, and where names are rooted."""

    #: In words, for the screen: ``this run``, ``the 12 tasks shown``.
    label: str
    #: The campaign's numbered directory.  Names in the archive start at its
    #: parent, so unpacking gives ``<campaign>/...`` like the handoff recipe does.
    root: Path
    #: One per selected task, whether or not it has run: `write` skips the absent.
    run_dirs: tuple[Path, ...]
    #: Files beside the run directories that say what they are: ``tasks.json``.
    extra: tuple[Path, ...]
    #: The archive's file name when the user does not choose one.
    default_name: str

    @classmethod
    def for_tasks(
        cls, tasks: Iterable[Task], tasks_path: Path, label: str, name: str
    ) -> ArchiveJob:
        """The runs of `tasks`, with ``tasks.json`` so the recipient knows what they were."""
        stamp = now().strftime("%Y%m%d-%H%M%S")
        return cls(
            label=label,
            root=tasks_path.resolve().parent,
            run_dirs=tuple(Path(t["run_dir"]) for t in tasks),
            extra=(tasks_path.resolve(),),
            default_name=f"{_file_safe(name)}-{stamp}.tgz",
        )


@dataclass(frozen=True, slots=True)
class ArchiveResult:
    path: Path
    #: Members written (directories, files, links), and the archive's size in bytes.
    members: int
    size: int
    #: Selected tasks that have no run directory (never started): nothing to put in.
    not_run: int
    #: Pickle files left out (`PICKLE_SUFFIXES`).
    pickles: int


def default_directory(scratch_root: Path = Path("/scratch")) -> Path:
    """Where an archive is offered to be written: the user's scratch, else home.

    Never the directory ``scut view`` was started in: that is often the user's
    experiment repository, and a file written there mid-campaign makes it dirty,
    which can stop the next ``scut submit`` (it checks the code it runs).
    Scratch is ``/scratch/<user>`` if that exists and is writable by us; it is a
    guess about one layout (DelftBlue's), so anywhere else it is home.
    """
    scratch = scratch_root / getpass.getuser()
    if scratch.is_dir() and os.access(scratch, os.W_OK):
        return scratch
    return Path.home()


def git_root(path: Path) -> Path | None:
    """The git work tree `path` is in, if any: the nearest parent with a ``.git``.

    Looked for by name, without running ``git``; a ``.git`` file (a worktree or
    submodule) counts as well as a directory.
    """
    where = path.expanduser().resolve()
    for parent in (where, *where.parents):
        if (parent / ".git").exists():
            return parent
    return None


def progress_bar(done: int, total: int, width: int = 40) -> str:
    """``████████░░░░`` for done of total: drawn in text, so it reads in any theme."""
    filled = width if total <= 0 else min(width, done * width // total)
    return "█" * filled + "░" * (width - filled)


def is_pickle(name: str) -> bool:
    return name.lower().endswith(PICKLE_SUFFIXES)


def _file_safe(name: str) -> str:
    """``sleep/arm=x/cases/a`` -> ``sleep_arm=x_cases_a``: a task id as one file name."""
    return "".join(c if c.isalnum() or c in "=.-+" else "_" for c in name).strip("_")


def human_size(n: float) -> str:
    if n < 1000:
        return f"{n:.0f} B"
    for unit in ("kB", "MB"):
        n /= 1000
        if n < 1000:
            return f"{n:.1f} {unit}"
    return f"{n / 1000:.1f} GB"


def count_members(run_dirs: Iterable[Path], cancelled: Callable[[], bool]) -> int:
    """How many members `tarfile.add` will visit under these existing directories.

    One per directory and one per entry in it, except pickles (see
    `PICKLE_SUFFIXES`); ``os.walk`` lists a symlink to a directory among
    ``dirnames`` without descending, which is also one member.
    """
    total = 0
    for run_dir in run_dirs:
        if cancelled():
            raise Cancelled
        for _, dirnames, filenames in os.walk(run_dir):
            total += len(dirnames) + sum(not is_pickle(f) for f in filenames)
        total += 1  # the directory itself
    return total


def check_destination(dest: Path, run_dirs: Sequence[Path]) -> None:
    """Refuse a destination that is inside a directory being archived: it would archive itself."""
    where = dest.resolve()
    for run_dir in run_dirs:
        if where.is_relative_to(run_dir.resolve()):
            raise ScutError(f"{dest} is inside {run_dir}, which is being archived; choose another")


def write(
    job: ArchiveJob,
    dest: Path,
    progress: Callable[[int, int], None],
    cancelled: Callable[[], bool] = lambda: False,
) -> ArchiveResult:
    """Write `job` as the gzipped tar `dest`, calling ``progress(done, total)`` as it goes.

    Raises `ScutError` if `dest` exists (it is never overwritten) or is inside a
    run directory, `Cancelled` if `cancelled()` turns true (the partial file is
    removed first), and `OSError` for what the filesystem says.
    """
    present = [d for d in job.run_dirs if d.is_dir()]
    check_destination(dest, present)
    total = count_members(present, cancelled) + len(job.extra)
    progress(0, total)
    done = pickles = 0
    last = time.monotonic()

    def step(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        nonlocal done, last, pickles
        if cancelled():
            raise Cancelled
        if not member.isdir() and is_pickle(member.name):
            pickles += 1
            return None  # `tarfile.add` leaves out what the filter returns None for
        done += 1
        if (t := time.monotonic()) - last >= REPORT_EVERY_S:
            last = t
            progress(done, total)
        return member

    try:
        # "x": fail if it exists.  Opened by name, so `tarfile` closes it.
        with tarfile.open(dest, "x:gz", compresslevel=COMPRESS_LEVEL) as tar:
            for path in job.extra:
                tar.add(path, arcname=_name(path, job.root), filter=step)
            for run_dir in present:
                tar.add(run_dir, arcname=_name(run_dir, job.root), filter=step)
    except FileExistsError:
        raise ScutError(f"{dest} exists already; choose another name") from None
    except BaseException:
        # Cancelled, or the disk filled: a half-written archive is worse than none.
        dest.unlink(missing_ok=True)
        raise
    progress(done, total)
    return ArchiveResult(dest, done, dest.stat().st_size, len(job.run_dirs) - len(present), pickles)


def _name(path: Path, root: Path) -> str:
    """The name in the archive: relative to the campaign's parent, else the bare name."""
    try:
        return str(path.resolve().relative_to(root.parent))
    except ValueError:
        return path.name
