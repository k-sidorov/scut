"""Halting a campaign when a dependency changes under it, and resuming it.

`scut.dependencies` checks the declared dependencies whenever a campaign is
submitted.  A Slurm campaign then waits in the queue, sometimes for days, and
a dependency rebuilt in that time would make the rest of it run something
else: half the campaign on one version, half on another, and nothing to say
which half is which.  So every run checks again, before and after it runs
(``wrap.py``, "Halting"), and the first to find a change writes
``<campaign>/HALTED.json``, which stops every run after it.

This module is the scut side of that:

* `node_checks`: what each run is told to check.  The ``file`` dependencies,
  with the hashes recorded at build, and the wrapper itself, with its hash at
  submit.  ``git`` and ``command`` dependencies are checked at submit only: a
  node may have neither git nor the tools, and has no network.
* `scut_fingerprint`: the code ``submit.slurm.run_one`` runs on a node.
  submitit pickles ``run_one`` by reference, so the node imports scut when the
  job *starts*, and a scut upgraded in between would run instead of the one
  that submitted.  ``run_one`` compares this with the value at submit and
  halts the same way on a difference.  It hashes the module files rather than
  using ``__version__``, which an editable checkout freezes at the last sync.
* `check`: before a runner starts anything.  It is ``dependencies.check``, and
  for a halted campaign also a resume: if every change the halt recorded has
  been undone, ``HALTED.json`` moves to ``halts/<time>.json`` and the campaign
  goes on; if not, a refusal says what the halt recorded.  Changing a
  dependency on purpose means a new campaign (``scut build``); the old one
  stays halted.
* `halted_outcome` and `put_back`: a halted run's task goes back to
  ``pending``, since nothing ran, or what ran ran against something else.  A
  run that saw the change happen is flagged ``dependency_changed``, so the
  evidence survives its rerun.

Why the queued tasks of a halted Slurm campaign are left to drain, each
exiting within a second, rather than cancelled from a node: every task then
accounts for itself in its own ``outcome.json``, and the wrapper stays unaware
of Slurm.  The waste is bounded by the quota, since ``submit`` adds nothing to
a halted campaign.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from . import clock, dependencies
from .config import SCUT_ITSELF, SCUT_WRAPPER, Refusal, ScutError
from .model import ExpectedFile, HaltChange, HaltPoint, HaltRecord, NodeChecks, Task, TasksFile
from .wrap import HALT_FILE, READ_ATTEMPTS, READ_PAUSE_S, create_halt, write_halted_outcome

#: The modules ``run_one`` executes on a node, relative to the scut package.
#: The wrapper is checked as a file of its own (`SCUT_WRAPPER`).
NODE_MODULES = ("submit/slurm.py", "submit/common.py", "halt.py")

REMEDY = (
    "restore what the halt names and `scut submit` again, which resumes the campaign; "
    "or, if the change was intended, `scut build` a new campaign"
)


def path(tasks_path: Path) -> Path:
    return tasks_path.parent / HALT_FILE


def read(tasks_path: Path) -> HaltRecord | None:
    """The campaign's halt record, or None if it is not halted."""
    try:
        text = path(tasks_path).read_text()
    except FileNotFoundError:
        return None
    return HaltRecord.from_json(json.loads(text))


def _digest(p: Path) -> str:
    """sha256 of a file's content; raises OSError if it cannot be read."""
    with p.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _sha256(p: Path) -> str | None:
    try:
        return _digest(p)
    except OSError:
        return None


class ScutUnreadableError(ScutError):
    """A module of scut could not be read, so its fingerprint cannot be had.

    Not a change: it says nothing about whether the scut is the one that
    submitted.  `submit.slurm.run_one` fails the task for it and does not halt
    the campaign.
    """


def _digest_with_retries(p: Path) -> str:
    """`_digest`, tried `READ_ATTEMPTS` times; the last error is `ScutUnreadableError`."""
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return _digest(p)
        except OSError as e:
            if attempt == READ_ATTEMPTS:
                raise ScutUnreadableError(
                    f"cannot read {p} after {attempt} tries, so scut cannot tell whether it "
                    f"is the scut that submitted: {e!r}"
                ) from e
            logger.warning(f"cannot read {p} (try {attempt} of {READ_ATTEMPTS}): {e!r}")
            time.sleep(READ_PAUSE_S)
    raise AssertionError("unreachable")


def scut_fingerprint() -> str:
    """sha256 over `NODE_MODULES`, as this scut has them now.

    Raises `ScutUnreadableError` if a module stays unreadable.  An unreadable
    file must not be hashed as if it were content: that once made the same
    scut look like a changed one.
    """
    package = Path(__file__).parent
    h = hashlib.sha256()
    for rel in NODE_MODULES:
        h.update(f"{rel} {_digest_with_retries(package / rel)}\n".encode())
    return h.hexdigest()


def node_checks(data: TasksFile, tasks_path: Path) -> NodeChecks:
    """What each run of `data` checks: the ``file`` dependencies and the wrapper.

    The wrapper is hashed now, at submit, so a later rewrite of it is caught.
    A wrapper that changed between build and submit is not; that needs its
    hash recorded at build.
    """
    expected = [
        ExpectedFile(name, Path(rec["file"]["path"]), rec["file"]["sha256"])
        for name, rec in data.get("dependencies", {}).items()
        if "file" in rec
    ]
    wrapper = Path(data["wrapper_path"])
    sha = _sha256(wrapper)
    if sha is not None:  # a missing wrapper fails every task anyway: nothing to pin
        expected.append(ExpectedFile(SCUT_WRAPPER, wrapper, sha))
    return NodeChecks(
        halt_file=path(tasks_path).absolute(),
        expected=expected,
        record_gpus=bool(data.get("resource_limits", {}).get("gpus")),
    )


def halt_for_scut(
    tasks_path: Path, expected: str, found: str, *, task_id: str | None, run_dir: str
) -> None:
    """``run_one``'s halt: the scut on the node is not the one that submitted."""
    change = HaltChange(SCUT_ITSELF, Path(__file__).parent, expected, found)
    # The wrapper takes plain dicts: it cannot import scut's types.
    create_halt(
        path(tasks_path),
        [change.to_json()],
        when=HaltPoint.START,
        task_id=task_id,
        run_dir=Path(run_dir),
    )
    write_halted_outcome(Path(run_dir))


def halted_outcome(outcome: Mapping[str, Any] | None) -> bool:
    """Whether a run's ``outcome.json`` says it halted, before or during its run."""
    return bool(outcome and (outcome.get("halted") or outcome.get("dependency_changed")))


def put_back(task: Task, outcome: dict[str, Any]) -> None:
    """A halted run's task goes back to ``pending`` (see the module docstring)."""
    task["status"] = "pending"
    if outcome.get("dependency_changed"):
        task["dependency_changed"] = True


def _current(change: HaltChange) -> str | None:
    if change.dependency == SCUT_ITSELF:
        try:
            return scut_fingerprint()
        except ScutUnreadableError:
            return None  # not restored as far as anyone can tell: `check` refuses
    return _sha256(change.path)


def check(data: TasksFile, tasks_path: Path, *, resume: bool = True) -> None:
    """Before anything of `data` runs: refuse if a dependency changed since
    ``build`` or, for a halted campaign, since the halt.

    A halted campaign whose changes are all undone is resumed: its halt record
    is archived (unless `resume` is False, as when only scheduling a run).
    """
    from . import alerts

    record = read(tasks_path)
    if record is None:
        dependencies.check(data, tasks_path)
        return
    # The runs that halted it emit this too; a later submit is the backstop.
    alerts.campaign_halted(tasks_path, record, data)
    try:
        dependencies.check(data, tasks_path)
    except Refusal as r:
        raise Refusal(
            f"{tasks_path} is {record.describe()}\nand now: {r.message}", REMEDY
        ) from None
    left = [c.dependency for c in record.changed if _current(c) != c.expected]
    if left:
        raise Refusal(
            f"{tasks_path} is {record.describe()}\nstill changed: {', '.join(left)}", REMEDY
        )
    if resume:
        archived = archive(tasks_path)
        logger.warning(
            f"resuming {tasks_path}: what halted it at {clock.iso(record.at)} is restored "
            f"(the halt record is now {archived})"
        )


def archive(tasks_path: Path) -> Path:
    """Move ``HALTED.json`` to ``halts/<time>.json``; never over an older one."""
    halts = tasks_path.parent / "halts"
    halts.mkdir(exist_ok=True)
    stamp = clock.now().strftime("%Y%m%dT%H%M%S")
    target, n = halts / f"{stamp}.json", 1
    while target.exists():
        n += 1
        target = halts / f"{stamp}-{n}.json"
    # A rename within one file system: atomic, also on NFS.
    path(tasks_path).replace(target)
    return target
