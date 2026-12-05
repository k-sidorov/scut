"""What the viewer shows that is not a widget: filtering tasks, and one task in full.

One task in full is a `TaskDetails`: its facts, factors, outcome, the
dependencies its run checked, and its events, already parsed and formatted as
strings, so that the screen only chooses how to draw them (and a test can
check them without drawing anything).

Plain functions over a `Snapshot` and ``tasks.json``, so they are tested
without a terminal; `scut.tui.app` only lays out what they return.
"""

from __future__ import annotations

import fnmatch
import json
import signal
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from scut.model import Task, TasksFile
from scut.snapshot.model import FINISHED, Snapshot, TaskView
from scut.tasks import task_argv
from scut.wrap import OUTCOME_FILE

#: The state tabs above the task table, in order; ``all`` shows every task.
STATE_FILTERS = ("all", "failed", "missing", "running", "queued", "pending", "done", "aborted")

#: ``key=pattern`` in a filter: which field of a `TaskView` it matches.
FILTER_KEYS: dict[str, Callable[[TaskView], str]] = {
    "arm": lambda v: str(v.arm),
    "state": lambda v: v.state,
    "input": lambda v: v.input,
    "set": lambda v: v.input_set,
    "node": lambda v: v.node,
}


@dataclass(frozen=True, slots=True)
class IdentityColumns:
    """The table columns that name a task: its program, each factor, its input set, its run name.

    A task's id is one string, ``program/factor=level+.../set/run``; the table
    shows its parts in columns instead, so a factor's name is in the header
    once and not in every row.  What the columns are depends on the campaign,
    hence this type: `of` finds them, `headers` names them, `cells` fills a row.
    """

    #: The factors of the config, in its order: one column each, between
    #: ``program`` and ``set``.
    factors: tuple[str, ...]

    @classmethod
    def of(cls, views: Iterable[TaskView]) -> IdentityColumns:
        """Read the factors off the arms rather than a config.

        The viewer has only ``tasks.json``, and a campaign extended with new
        arms may have gained a factor, which then shows blank for the older
        tasks.  Distinct arms are few, tasks may be 10^5.
        """
        names: dict[str, None] = {}
        for arm in {v.arm for v in views}:
            names.update(dict.fromkeys(k for k, _ in arm.levels))
        return cls(tuple(names))

    @property
    def headers(self) -> tuple[str, ...]:
        return ("program", *self.factors, "set", "run")

    def cells(self, view: TaskView) -> tuple[str, ...]:
        """One string per header, for `view`; a factor its arm does not have is blank."""
        levels = dict(view.arm.levels)
        return (
            view.arm.program,
            *(levels.get(f, "") for f in self.factors),
            view.input_set,
            view.run_name,
        )


@dataclass(frozen=True, slots=True)
class Query:
    """Which tasks the table shows: the state tab and what was typed after ``/``.

    A predicate on tasks: ``[v for v in tasks if query(v)]``.
    """

    #: The state tab (`STATE_FILTERS`); ``all`` keeps every state.
    state: str = "all"
    #: ``(key, glob)`` of every ``key=glob`` typed; each must match its field.
    fields: tuple[tuple[str, str], ...] = ()
    #: Every other word typed; each must be in the task id.
    words: tuple[str, ...] = ()
    #: Typed keys that are not in `FILTER_KEYS`, to say so rather than match nothing.
    unknown: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str, state: str = "all") -> Query:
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
        return cls(state, tuple(fields), tuple(words), tuple(unknown))

    def __call__(self, v: TaskView) -> bool:
        # "failed" also means "killed": both ended badly, and both want a look.
        wanted = {self.state, "killed"} if self.state == "failed" else {self.state}
        if self.state != "all" and v.state not in wanted:
            return False
        return all(
            fnmatch.fnmatchcase(FILTER_KEYS[key](v), pattern) for key, pattern in self.fields
        ) and all(w in v.id for w in self.words)


@dataclass(frozen=True, slots=True)
class AbortEffects:
    """What `scut abort` would do to the campaign as the snapshot shows it, in tasks.

    `scut.abort` settles what has finished first, so a task whose outcome is
    there but not yet recorded counts as finished here, as it does there.
    """

    #: In Slurm's queue or running (or submitted, if Slurm was not asked): cancelled.
    in_slurm: int
    #: Pending or interrupted: marked ``aborted`` without ever having been submitted.
    not_submitted: int
    #: Submitted, gone from the queue, with no outcome: marked ``aborted``.
    missing: int
    #: Done, failed or killed: left as they are, results included.
    kept: int

    @property
    def to_abort(self) -> int:
        return self.in_slurm + self.not_submitted + self.missing

    @classmethod
    def of(cls, s: Snapshot) -> AbortEffects:
        n = s.effective
        return cls(
            in_slurm=n.get("queued", 0) + n.get("running", 0) + n.get("submitted", 0),
            not_submitted=n.get("pending", 0) + n.get("interrupted", 0),
            missing=n.get("missing", 0),
            kept=sum(n.get(state, 0) for state in FINISHED),
        )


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


@dataclass(frozen=True, slots=True)
class Fact:
    """One labelled value in the details screen."""

    label: str
    value: str
    #: Drawn as a problem: a non-zero exit, a missing product.
    bad: bool = False


@dataclass(frozen=True, slots=True)
class FactorLevel:
    """One factor of a task, and the level it runs at."""

    name: str
    level: str
    #: A table factor's tokens for this level (``[factors.<name>]``); empty otherwise.
    tokens: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LogTail:
    #: ``stderr`` or ``stdout``.
    name: str
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Event:
    """One line of the events file, as the screen shows it."""

    type: str
    #: The event's ``log_time_us``, if it has one.
    at: datetime | None
    #: Everything else, ``key=value``.
    fields: tuple[Fact, ...]


@dataclass(frozen=True, slots=True)
class Dependency:
    """One file a run checked before it started (``outcome.json``'s ``dependencies``)."""

    name: str
    path: str
    sha256: str
    #: Its sha256 when the run found it different (``dependency_changed``); None
    #: if it was missing or unreadable.  Meaningful only when `changed`.
    found: str | None = None
    changed: bool = False


@dataclass(frozen=True, slots=True)
class TaskDetails:
    """Everything about one task: where, what ran, how it ended, its logs."""

    id: str
    view: TaskView
    #: Where it ran and what it read, in the order the screen lists them.
    facts: tuple[Fact, ...]
    factors: tuple[FactorLevel, ...]
    argv: tuple[str, ...]
    #: ``outcome.json`` as facts; None until the run has ended.
    outcome: tuple[Fact, ...] | None
    #: The files the run checked, from ``outcome.json``: kept out of `outcome`
    #: because they are the same in every healthy run, and drawn as a table.
    dependencies: tuple[Dependency, ...]
    logs: tuple[LogTail, ...]
    #: submitit's logs, listed when the run dir has no stdout/stderr of its own.
    slurm_logs: tuple[Path, ...]
    events_file: Path | None
    events: tuple[Event, ...]


def details(task: Task, view: TaskView, data: TasksFile, tasks_path: Path) -> TaskDetails:
    """One task in full, for `scut.tui.app.DetailsScreen` to lay out."""
    run_dir = Path(task["run_dir"])
    facts = []
    if view.node or view.elapsed:
        facts += [Fact("node", view.node or "?"), Fact("elapsed", view.elapsed or "?")]
    if view.job_id:
        facts.append(Fact("slurm job", view.job_id))
    facts += [
        Fact("run dir", str(run_dir)),
        Fact("input", f"{task['kind']} {task['file']}"),
        Fact("parser", task.get("parser") or "(none)"),
    ]
    if products := task.get("products"):
        facts.append(Fact("products", ", ".join(products)))

    tokens = data.get("level_tokens", {})
    factors = tuple(
        FactorLevel(name, str(level), tuple(tokens.get(name, {}).get(str(level), ())))
        for name, level in task.get("factors", {}).items()
    )
    has_own_logs = (run_dir / "stdout").exists() or (run_dir / "stderr").exists()
    events_file = newest_events(run_dir)
    outcome = _read_outcome(run_dir)
    return TaskDetails(
        id=task["id"],
        view=view,
        facts=tuple(facts),
        factors=factors,
        argv=tuple(task_argv(task, data)),
        outcome=None if outcome is None else _outcome(outcome),
        dependencies=() if outcome is None else _dependencies(outcome),
        logs=tuple(
            LogTail(name, tuple(got))
            for name in ("stderr", "stdout")
            if (got := tail(run_dir / name)) is not None
        ),
        slurm_logs=() if has_own_logs else tuple(slurm_logs(tasks_path, task.get("slurm_job_id"))),
        events_file=events_file,
        events=_events(events_file) if events_file else (),
    )


def _time_us(epoch_us: object) -> datetime | None:
    """A time as scut writes them (integer microseconds, `wrap.now_us`), as a local time."""
    if not isinstance(epoch_us, int):
        return None
    return datetime.fromtimestamp(epoch_us / 1e6).astimezone()


def duration(seconds: float) -> str:
    """``0.1 s``, ``42 s``, ``1:02:03``: short, and exact where it is short."""
    if seconds < 10:  # below this, tenths are worth showing
        return f"{seconds:.1f} s"
    if seconds < 60:
        return f"{seconds:.0f} s"
    return str(timedelta(seconds=round(seconds)))


def _read_outcome(run_dir: Path) -> dict[str, object] | None:
    """``outcome.json`` (written by `scut.wrap`), or None until the run has ended."""
    try:
        outcome = json.loads((run_dir / OUTCOME_FILE).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return outcome if isinstance(outcome, dict) else None


def _dependencies(outcome: Mapping[str, object]) -> tuple[Dependency, ...]:
    """``dependencies`` and ``dependency_changed`` as one row per file.

    A changed file normally appears in both; one that is only in
    ``dependency_changed`` is listed all the same, so a halt is never hidden.
    """
    declared = outcome.get("dependencies")
    changed_list = outcome.get("dependency_changed")
    changed = {
        str(c.get("dependency")): c
        for c in (changed_list if isinstance(changed_list, list) else [])
        if isinstance(c, dict)
    }
    out = []
    for name, rec in (declared if isinstance(declared, dict) else {}).items():
        if not isinstance(rec, dict):
            continue
        c = changed.pop(name, None)
        out.append(
            Dependency(
                name=name,
                path=str(rec.get("path", "?")),
                sha256=str(rec.get("sha256", "?")),
                found=None if c is None or c.get("found") is None else str(c["found"]),
                changed=c is not None,
            )
        )
    out += [
        Dependency(
            name=name,
            path=str(c.get("path", "?")),
            sha256=str(c.get("expected", "?")),
            found=None if c.get("found") is None else str(c["found"]),
            changed=True,
        )
        for name, c in changed.items()
    ]
    return tuple(out)


def _outcome(raw: Mapping[str, object]) -> tuple[Fact, ...]:
    """``outcome.json`` as facts: times as times, products one per line.  A field
    this scut does not know is shown as it is; the dependencies are left to
    `_dependencies`."""
    outcome = dict(raw)
    outcome.pop("dependencies", None)
    outcome.pop("dependency_changed", None)
    out = []
    code = outcome.pop("exit_code", None)
    out.append(Fact("exit code", str(code), bad=code != 0))
    if (sig := outcome.pop("signal", None)) is not None:
        try:
            name = signal.Signals(sig).name if isinstance(sig, int) else "?"
        except ValueError:
            name = "?"
        out.append(Fact("killed by", f"signal {sig} ({name})", bad=True))
    # The program's own span; the wrapper's times around it (its checks) are
    # popped too, so they are not listed again below as unknown fields.
    started, finished = (
        _time_us(outcome.pop("program_started_at_us", None)),
        _time_us(outcome.pop("program_exited_at_us", None)),
    )
    outcome.pop("started_at_us", None)
    outcome.pop("finished_at_us", None)
    if started:
        out.append(Fact("started", f"{started:%Y-%m-%d %H:%M:%S}"))
    if finished:
        took = f"  ({duration((finished - started).total_seconds())})" if started else ""
        out.append(Fact("finished", f"{finished:%Y-%m-%d %H:%M:%S}{took}"))
    if host := outcome.pop("host", None):
        out.append(Fact("host", str(host)))
    if "produced" in outcome:
        produced = bool(outcome.pop("produced"))
        out.append(Fact("produced", "yes" if produced else "no", bad=not produced))
    products = outcome.pop("products", None)
    for name, found in (products if isinstance(products, dict) else {}).items():
        if not isinstance(found, dict):
            out.append(Fact(f"  {name}", "missing", bad=True))
        else:
            size = found.get("size")
            out.append(Fact(f"  {name}", f"{size} bytes", bad=not size))
    out += [Fact(k, json.dumps(v)) for k, v in outcome.items()]
    return tuple(out)


def _events(path: Path) -> tuple[Event, ...]:
    out = []
    for raw in tail(path, 15) or []:
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        out.append(
            Event(
                type=str(event.pop("type", None) or "?"),
                at=_time_us(event.pop("log_time_us", None)),
                # The wrapper's own stamp on every event: noise here.
                fields=tuple(
                    Fact(k, v if isinstance(v, str) else json.dumps(v))
                    for k, v in event.items()
                    if k != "_ts_us"
                ),
            )
        )
    return tuple(out)
