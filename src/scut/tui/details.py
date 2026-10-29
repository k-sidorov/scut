"""What the viewer shows that is not a widget: filtering tasks, and one task in full.

Plain functions over a `Snapshot` and ``tasks.json``, so they are tested
without a terminal; `scut.tui.app` only lays out what they return.
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scut.model import Task, TasksFile
from scut.snapshot import Snapshot, TaskView
from scut.tasks import task_argv
from scut.wrap import OUTCOME_FILE

#: The state tabs above the task table, in order; ``all`` shows every task.
STATE_FILTERS = ("all", "failed", "missing", "running", "queued", "pending", "done")

#: ``key=pattern`` in a filter: which field of a `TaskView` it matches.
FILTER_KEYS: dict[str, Callable[[TaskView], str]] = {
    "arm": lambda v: v.arm,
    "state": lambda v: v.state,
    "input": lambda v: v.input,
    "set": lambda v: v.input.split("/", 1)[0],
    "node": lambda v: v.node,
}


@dataclass(frozen=True, slots=True)
class Query:
    """A parsed filter: every ``key=pattern`` must match, and every word be in the id."""

    fields: tuple[tuple[str, str], ...]
    words: tuple[str, ...]
    #: Keys that are not in `FILTER_KEYS`, to say so rather than match nothing.
    unknown: tuple[str, ...] = ()


def parse_query(text: str) -> Query:
    """``arm=alpha/* state=failed i0017`` -> a `Query`.  Patterns are shell globs."""
    fields, words, unknown = [], [], []
    for token in text.split():
        key, eq, pattern = token.partition("=")
        if not eq:
            words.append(token)
        elif key in FILTER_KEYS:
            fields.append((key, pattern))
        else:
            unknown.append(key)
    return Query(tuple(fields), tuple(words), tuple(unknown))


def matches(v: TaskView, q: Query, state: str = "all") -> bool:
    # "failed" also means "killed": both ended badly, and both want a look.
    wanted = {state, "killed"} if state == "failed" else {state}
    if state != "all" and v.state not in wanted:
        return False
    for key, pattern in q.fields:
        if not fnmatch.fnmatchcase(FILTER_KEYS[key](v), pattern):
            return False
    return all(w in v.id for w in q.words)


def select(s: Snapshot, query: str, state: str = "all") -> list[TaskView]:
    q = parse_query(query)
    return [v for v in s.tasks if matches(v, q, state)]


def tail(path: Path, lines: int = 20, *, max_bytes: int = 64 * 1024) -> list[str] | None:
    """The last `lines` of a file, reading at most `max_bytes` of it; None if absent."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            data = fh.read()
    except (FileNotFoundError, IsADirectoryError):
        return None
    text = data.decode("utf-8", errors="replace").splitlines()
    return text[-lines:]


def newest_events(run_dir: Path) -> Path | None:
    files = sorted((run_dir / "events").glob("events-*.jsonl"))
    return files[-1] if files else None


def slurm_logs(tasks_path: Path, job_id: str | None) -> list[Path]:
    """submitit's own logs of this array task (``slurmlogs/<job>_<n>_log.out|err``)."""
    if not job_id:
        return []
    return sorted((tasks_path.parent / "slurmlogs").glob(f"{job_id}_*_log.*"))


def log_files(task: Task, tasks_path: Path) -> list[Path]:
    """Every log worth paging through for `task`, most useful first."""
    run_dir = Path(task["run_dir"])
    found = [p for p in (run_dir / "stderr", run_dir / "stdout") if p.is_file()]
    found += slurm_logs(tasks_path, task.get("slurm_job_id"))
    if ev := newest_events(run_dir):
        found.append(ev)
    return found


def details(task: Task, view: TaskView, data: TasksFile, tasks_path: Path) -> list[str]:
    """Everything about one task, as lines: where, what ran, how it ended, its logs."""
    run_dir = Path(task["run_dir"])
    lines = [
        task["id"],
        "",
        f"state      {view.state}" + (f"  ({view.detail})" if view.detail else ""),
    ]
    if view.node or view.elapsed:
        lines.append(f"node       {view.node or '?'}   elapsed {view.elapsed or '?'}")
    if view.job_id:
        lines.append(f"slurm job  {view.job_id}")
    lines += [
        f"run dir    {run_dir}",
        f"input      {task['kind']} {task['file']}",
    ]
    if task.get("factors"):
        lines.append(f"factors    {task['factors']}")
    lines.append(f"parser     {task.get('parser') or '(none)'}")
    if products := task.get("products"):
        lines.append(f"products   {', '.join(products)}")
    lines += ["", "argv", "  " + " ".join(task_argv(task, data))]

    return lines + _outcome_lines(run_dir) + _log_lines(task, run_dir, tasks_path)


def _outcome_lines(run_dir: Path) -> list[str]:
    try:
        outcome = json.loads((run_dir / OUTCOME_FILE).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return ["", OUTCOME_FILE, "  (none yet)"]
    return ["", OUTCOME_FILE] + ["  " + x for x in json.dumps(outcome, indent=2).splitlines()]


def _log_lines(task: Task, run_dir: Path, tasks_path: Path) -> list[str]:
    """The tails of stderr/stdout, or where submitit's logs are; the last events."""
    lines: list[str] = []
    for name in ("stderr", "stdout"):
        got = tail(run_dir / name)
        if got is not None:
            lines += ["", f"{name} (last {len(got)} lines)"] + ["  " + x for x in got]
    if not (run_dir / "stdout").exists() and not (run_dir / "stderr").exists():
        logs = slurm_logs(tasks_path, task.get("slurm_job_id"))
        lines += ["", "no stdout/stderr in the run dir (no --redir, or not started)"]
        lines += [f"  submitit log: {p}" for p in logs]

    if ev := newest_events(run_dir):
        got = tail(ev, 15) or []
        shown = []
        for raw in got:
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = str(event.get("type") or "?")
            # _ts is the wrapper's own stamp on every event: noise at this width.
            rest = {k: v for k, v in event.items() if k not in ("type", "_ts")}
            shown.append(f"  {kind:<14s} {json.dumps(rest)[:160]}")
        lines += ["", f"events ({ev.name}, last {len(shown)})", *shown]
    return lines
