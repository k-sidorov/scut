"""What a single task is doing now, worked out from what was read about it.

Pure: no file or process is touched.  The table of states is in
`scut.snapshot`'s docstring.
"""

from __future__ import annotations

import socket
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from scut.halt import halted_outcome
from scut.model import Task

from .model import AcctRow, Arm, QueueRow, TaskView


def missing_kind(row: AcctRow | None) -> str:
    """Why a task went missing, from its ``sacct`` State (``CANCELLED by 1234`` too)."""
    if row is None:
        return "unknown"
    state = row.state.split()[0] if row.state else ""
    return {
        "TIMEOUT": "timeout",
        "DEADLINE": "timeout",
        "OUT_OF_MEMORY": "oom",
        "NODE_FAIL": "node_fail",
        "BOOT_FAIL": "node_fail",
        "CANCELLED": "cancelled",
        "PREEMPTED": "cancelled",
    }.get(state, "unknown")


def input_of(task: Task) -> str:
    """``<input set>/<run name>``: what an input's arms have in common.

    The task id is ``<arm>/<input set>/<run name>`` (see `tasks.build_tasks`);
    this is the id with the arm cut off the front.
    """
    prefix = f"{Arm.of(task)}/"
    return task["id"][len(prefix) :] if task["id"].startswith(prefix) else task["id"]


def short_host(name: str) -> str:
    """``gpu-07.cluster.example`` -> ``gpu-07``: Slurm's NodeList uses the short name."""
    return name.split(".", 1)[0]


def _elapsed_since(started: str | None, now: datetime) -> str:
    if not started:
        return ""
    try:
        seconds = int((now - datetime.fromisoformat(started)).total_seconds())
    except ValueError:
        return ""
    return format_seconds(seconds)


def format_seconds(seconds: float) -> str:
    """``H:MM:SS`` (``D-HH:MM:SS`` past a day), as Slurm writes elapsed times."""
    s = max(0, int(seconds))
    days, s = divmod(s, 86400)
    text = f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{days}-{text}" if days else text


def _settled(
    task: Task, out: Mapping[str, Any] | None, oom_jobs: Collection[str]
) -> TaskView | None:
    """A finished task's view, from its record or its outcome; None if it isn't.

    `oom_jobs` are the Slurm jobs known to have a step ended ``OUT_OF_MEMORY``.
    One of them makes a ``done`` task ``done (oom)``: it stays done, since the
    program exited 0 and may have written all it should, and whether that is
    good enough is the user's call (#100).
    """
    if task["status"] in ("done", "failed"):
        code, signal = task.get("exit_code"), task.get("killed_by")
    elif task["status"] == "submitted" and out is not None and not halted_outcome(out):
        # As `products.reconcile` decides it.  A halted run's outcome is not an
        # end: it is what the *previous* submission left (it stays until the
        # new wrapper starts and clears it), see `task_view`.
        code, signal = out.get("exit_code"), out.get("signal")
    else:
        return None
    oom = False
    if signal is not None:
        state, detail = "killed", f"signal {signal}"
    elif code == 0:
        oom = str(task.get("slurm_job_id") or "") in oom_jobs
        state, detail = "done", "oom" if oom else ""
    else:
        state, detail = "failed", f"exit {code}"
    node, elapsed = "", ""
    if out is not None:
        node = short_host(str(out.get("host") or ""))
        # The program's own time: the wrapper's checks before and after it are
        # scut's, not the run's (see ``wrap.write_outcome``).
        if out.get("program_started_at_us") and out.get("program_exited_at_us"):
            elapsed = format_seconds(
                (out["program_exited_at_us"] - out["program_started_at_us"]) / 1e6
            )
    return TaskView(
        index=-1,
        id=task["id"],
        arm=Arm.of(task),
        input=input_of(task),
        state=state,
        detail=detail,
        node=node,
        elapsed=elapsed,
        job_id=task.get("slurm_job_id"),
        oom=oom,
    )


def task_view(  # noqa: PLR0911 -- one return per row of the docstring's table
    i: int,
    task: Task,
    *,
    outcome: Mapping[str, Any] | None,
    queue: dict[str, QueueRow] | None,
    acct: dict[str, AcctRow],
    local_running: dict[str, str],
    now: datetime,
    read: bool = True,
    oom_jobs: Collection[str] = frozenset(),
) -> TaskView:
    """One task's effective state; see the table in the module docstring.

    `read` is False while the task's ``outcome.json`` has not been looked for
    yet (a partial snapshot): a submitted task is then ``reading``, since
    without its outcome Slurm's view of it could be stale.
    """
    base = TaskView(
        index=i,
        id=task["id"],
        arm=Arm.of(task),
        input=input_of(task),
        state="pending",
        job_id=task.get("slurm_job_id"),
    )
    settled = _settled(task, outcome, oom_jobs)
    if settled is not None:
        return replace(settled, index=i)
    if task["status"] == "aborted":
        # `scut abort` moved it here; whatever it left in its run dir is partial.
        return replace(base, state="aborted")
    if task["status"] == "pending":
        if task["id"] in local_running:
            return replace(
                base,
                state="running",
                node=short_host(socket.gethostname()),
                elapsed=_elapsed_since(local_running[task["id"]], now),
                detail="local",
            )
        if task.get("interrupted"):
            return replace(base, state="interrupted", detail=f"exit {task.get('last_exit_code')}")
        return base
    # submitted, no outcome yet (or only a halted run's, which is stale if the
    # task has been submitted again)
    if not read:
        return replace(base, state="reading")
    jid = str(task.get("slurm_job_id") or "")
    halted = halted_outcome(outcome)
    if queue is None:  # Slurm not asked: say what is known, no more
        if halted:  # the halt put it back; whether it was resubmitted, nothing says
            return replace(base, state="pending", detail="halted")
        return replace(base, state="submitted" if jid else "pending")
    row = queue.get(jid)
    if row is None and halted:
        # Not in the queue and its last word was a halt: `submit` will put it back.
        return replace(base, state="pending", detail="halted")
    if row is not None:
        # squeue states (``%T``) that mean "has a node"; any other is waiting
        # (``PENDING``, ``REQUEUED``, ...), and its reason says why.
        on_node = {"RUNNING", "COMPLETING", "CONFIGURING", "SUSPENDED", "STOPPED", "SIGNALING"}
        if row.state in on_node:
            return replace(base, state="running", node=row.node, elapsed=row.elapsed)
        return replace(base, state="queued", detail=row.reason or row.state.lower())
    a = acct.get(jid)
    kind = missing_kind(a)
    return replace(
        base,
        state="missing",
        detail=kind if a is None or kind != "unknown" else f"unknown ({a.state})",
        node=a.node if a else "",
        elapsed=a.elapsed if a else "",
    )
