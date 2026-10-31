"""What the Slurm and local runners share: the lock, atomic persistence, and
starting one task's process."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from scut.config import Refusal
from scut.model import Task, TasksFile

LOCKED = 3  # exit code: another scut run holds this task set
HALTED = 75  # exit code: a local run stopped because the campaign halted (`scut.halt`)


@contextmanager
def task_lock(tasks_path: Path) -> Iterator[bool]:
    """Yield whether this process holds the task set's lock.

    Held for the whole of a local run, and around a Slurm submission, so a
    scheduled run and a manual ``scut submit`` can never both claim a task.
    """
    lock = tasks_path.with_name(tasks_path.name + ".lock")
    with lock.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def pending_tasks(data: TasksFile, limit: int | None = None) -> list[Task]:
    """The pending tasks in list order, at most `limit` of them."""
    pending = [t for t in data["tasks"] if t["status"] == "pending"]
    return pending if limit is None else pending[:limit]


def check_wrapper_python(data: TasksFile, tasks: list[Task]) -> None:
    """Refuse when the interpreter recorded at build time is gone.

    A retired software stack would otherwise fail every task in the queue,
    one by one, instead of once here.  Legacy tasks name their own wrapper.
    """
    python = data["wrapper_python"]
    if any(t.get("wrapped", True) for t in tasks) and not os.access(python, os.X_OK):
        raise Refusal(
            f"the wrapper interpreter {python}, recorded when this campaign was "
            f"built, no longer exists",
            "`module load` a Python >= 3.9 and rebuild the campaign with `scut build`",
        )


def start_one(
    argv: list[str],
    run_dir: str,
    stdout: int | IO[Any] | None = None,
    *,
    own_group: bool = False,
) -> subprocess.Popen[bytes]:
    """Start one task's wrapper.

    With `own_group`, the wrapper leads a new session, so it and everything its
    program starts form one process group whose id is the wrapper's pid: the
    task, not just the program, can then be signalled as a unit.
    """
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["EXPERIMENT_RUN_DIR"] = run_dir
    return subprocess.Popen(
        # Not Path(): it would turn ./prog into prog, a $PATH lookup.
        [os.path.expanduser(argv[0]), *list(argv[1:])],  # noqa: PTH111 -- see above
        env=env,
        stdout=stdout,
        start_new_session=own_group,
    )


def persist(data: TasksFile, tasks_path: Path) -> None:
    """Atomic replace: a crash mid-write must not truncate the task set."""
    tmp = tasks_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(tasks_path)


def write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    tmp.replace(path)
