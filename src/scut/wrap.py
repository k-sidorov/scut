#!/usr/bin/env python3
"""The per-run wrapper: run one command, tee it, parse it, record it.

**This module is stdlib-only, on purpose, and must stay that way.**  It is
started by a *system* ``python3`` on the compute node -- not scut's own venv and
not the experiment's -- so that a batch job never has to have scut's environment
active in order to run its own program.  Importing anything third-party here
would silently couple the two.  (It is also why this file is executable and
carries a shebang: it can always be run directly.)

Users do not normally invoke this.  ``scut submit`` starts it; ``scut run`` is
the same thing by hand, for debugging one cell.

What it produces in the run directory:

    stdout, stderr        the raw streams (with ``--redir``), **flushed per line**
    events/events-<ts>.jsonl   one JSON object per event, **flushed per line**
    argv.json             exactly what was run
    env.txt               the environment (with ``--output-envs``)
    outcome.json          written last, after exit: exit code, signal, products,
                          host, start and end time

The flush is not incidental: the runs you most want to inspect are the ones
killed at the wall clock, and an unflushed buffer is exactly what you lose.
That holds for all three files: a wrapper killed outright (SIGKILL after
Slurm's KillWait, the OOM killer, srun ending the step) used to leave
``stdout`` and ``stderr`` empty beside a full events file, and ``scut replay``
reads exactly those two (#57).  For the same reason the program's pipes are
read as the bytes arrive (`LineSplitter`), so no line waits in the wrapper's
memory either.

``outcome.json`` is the run's sentinel.  It is removed when a run starts and
written atomically once it has exited, so its presence means "this run
finished", and its ``produced`` field means "exited 0, unsignalled, and left
every declared ``--product`` non-empty in the run dir".  A killed run is never
``produced``, whatever it left lying around, which is why programs need no
write-to-temp-then-rename of their own.  A run that Slurm restarted (a requeued
array task) also says ``restarts``; what the attempt before it left is moved
to ``attempts/<n>/`` by ``submit.slurm.run_one`` before this starts (#71).

**Halting.**  A campaign can wait in a Slurm queue for days, and a dependency
rebuilt in that time would make its remaining runs run something else, with
nothing to say which runs did.  So ``scut submit`` passes the sha256 of every
declared ``file`` dependency, and of this file, as ``--expect-file``, and the
campaign's ``HALTED.json`` as ``--halt-file``:

* before anything else, a run whose ``--halt-file`` exists starts nothing;
* before the program starts, every expected file is hashed again, and a
  mismatch (a missing file included) creates the halt file;
* after the program exits, they are hashed again: a file can change while a
  run is in its first minutes, before the program even opens it.  A mismatch
  creates the halt file if it is absent, and the run is not ``produced``.

Each case exits `HALT_EXIT` and says so in ``outcome.json`` (``halted``, or
``dependency_changed``), and the runner puts the task back to ``pending``.
The halt file is published by hard link, which is atomic on NFS and fails if
the name is taken, so the first run to notice wins and its record stays.
A read that *fails* (an ``OSError`` other than "no such file") is not a
mismatch: a node's view of ``/home`` or ``/scratch`` can fail once and work a
moment later, and a halt on it stopped a campaign whose files had not changed.
Such a read is tried again (`READ_ATTEMPTS`), and if it keeps failing the run
gives no verdict: it exits `UNREADABLE_EXIT` with ``unreadable`` in its
``outcome.json`` saying what could not be read, which makes its task
``failed``, and nothing is halted.  The same goes for the other reads the
wrapper depends on (the halt file, the products it hashes).  A file that is
gone, or whose content differs, is still a change.

Each file is opened afresh for every check: on DelftBlue a fresh open saw a
file replaced on another host within about five seconds, so one mismatch is
taken at its word rather than confirmed by a second.  ``git`` and ``command``
dependencies are not checked here: a node may have neither git nor the tools,
and has no network.
"""

from __future__ import annotations

import argparse
import codecs
import contextlib
import hashlib
import importlib.util
import io
import json
import locale
import os
import selectors
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType, ModuleType
from typing import IO, Any, Callable, Protocol, TypeVar

OUTCOME_FILE = "outcome.json"
#: The campaign file whose presence stops every later run; see the module docstring.
HALT_FILE = "HALTED.json"
#: The exit code of a halted run: ``EX_TEMPFAIL``, "the task is fine, its
#: environment is not; retry later".  A runner trusts it only together with
#: an outcome that says ``halted`` or ``dependency_changed``, since a program
#: may exit 75 by itself.
HALT_EXIT = 75
#: The exit code of a run that could not tell whether it may run, or whether it
#: ran against what it should, because a read kept failing: ``EX_IOERR``.  Not a
#: halt: nothing is known to have changed.  The task is ``failed``.
UNREADABLE_EXIT = 74
#: Tries at a read that fails, and the seconds between them.  A read from a node
#: can fail with a stale NFS handle or an I/O error and work a moment later.
READ_ATTEMPTS = 4
READ_PAUSE_S = 2.0

T = TypeVar("T")


@dataclass(frozen=True)
class Expected:
    """A file a run must find unchanged: a declared ``file`` dependency, or the wrapper."""

    #: The ``[dependency.<name>]`` it was declared as, or ``scut-wrapper``.
    name: str
    path: str
    sha256: str


def now_us() -> int:
    """The time, as integer microseconds since the Unix epoch: how scut writes every time.

    An integer, because JSON readers commonly hold numbers as IEEE 754 doubles,
    which keep an integer exactly only up to 2**53 (RFC 8259, section 6):
    microseconds since the epoch stay below that until about 2255, nanoseconds
    passed it in April 1970.  Microseconds, because that is about as fine as
    the clock is: PEP 564's annex measured ``time.time_ns()`` on Linux
    advancing in steps of about 84 ns, so the last three digits of a
    nanosecond count would be noise posing as precision.
    """
    return time.time_ns() // 1000


class Context:
    """What a parser is handed: the run directory, and a way to emit events."""

    def __init__(self, run_dir: str | Path, argv: list[str]) -> None:
        self.run_dir = Path(run_dir)
        self.argv = argv
        # When the Context was made, in microseconds (see `now_us`).
        self.start_time_us = now_us()
        self.events_path = self._init_events_file()
        # Scratch space for a stateful parser, which sets it in ``on_start``.
        #
        # It belongs here rather than at module level because a Context is built
        # once per run, while the parser *module* is loaded once per process and
        # reused across every run of a ``replay --root`` sweep -- state kept on
        # the module would leak from one run into the next.
        self.state: Any = None
        self.killed_by: int | None = None  # the signal forwarded to the child, if any
        # See `emit`: lines waiting to be written, and whether a write is under way.
        self._unwritten: list[str] = []
        self._writing = False
        # When `run_live` started the program and got it back, in microseconds
        # (see `now_us`), for ``outcome.json``; None until it does.
        self.program_started_at_us: int | None = None
        self.program_exited_at_us: int | None = None

    def _init_events_file(self) -> IO[str]:
        events_dir = self.run_dir / "events"
        events_dir.mkdir(parents=True, exist_ok=True)
        path = events_dir / f"events-{self.start_time_us // 1_000_000}.jsonl"
        return path.open("a", buffering=1)  # line-buffered: see module docstring

    def emit(self, event: dict[str, Any]) -> None:
        """Record an event; safe from a signal handler, even in the middle of another ``emit``.

        A handler runs between two bytecodes of whatever it interrupts, and a text file
        refuses a write begun inside another write (``RuntimeError: reentrant call``).  Two
        signals close together did that at a run's time limit: the first handler's ``emit``
        was interrupted by the second's, the wrapper died with exit 1 and left no
        ``outcome.json``.  So a nested ``emit`` only queues its line, and the ``emit`` it
        interrupted writes it when its own write is done: nothing is lost, and the lines
        keep the order they were written in.
        """
        event = dict(event)
        event["_ts_us"] = now_us()
        self._unwritten.append(json.dumps(event) + "\n")
        # The outer loop looks again after `_writing` is cleared: a handler that queued its line
        # after the inner loop saw the queue empty, but before the flag went down, was told
        # that someone else would write it.
        while not self._writing and self._unwritten:
            self._writing = True
            try:
                while self._unwritten:
                    self.events_path.write(self._unwritten.pop(0))
            finally:
                self._writing = False

    def close(self) -> None:
        self.events_path.close()


class Parser(Protocol):
    """The plugin API, for reading: what a ``--parser`` file may define.

    Every hook is **optional** -- a parser defines the ones it needs, as plain
    module-level functions, and the wrapper calls only those that exist (which
    is why dispatch is ``hasattr``, not this Protocol).  Each gets the run's
    `Context`; ``ctx.emit({...})`` records an event, and ``ctx.state`` is the
    parser's own per-run scratch space.

    A parser runs under the same interpreter as the wrapper: the compute
    node's ``python3``, **3.9 or newer**, with only the standard library.
    """

    def on_start(self, ctx: Context) -> None:
        """Before the command starts (or before a replay reads anything)."""

    def on_stdout(self, ctx: Context, line: str) -> None:
        """Each line of the command's stdout, without its newline."""

    def on_stderr(self, ctx: Context, line: str) -> None:
        """Each line of the command's stderr, without its newline."""

    def on_exit(self, ctx: Context, code: int | None) -> None:
        """After the command exits; `code` is None in a replay."""


def load_parser(path: str | Path) -> ModuleType:
    """Import a parser given by *path*, so that it can import its siblings.

    A parser is loaded by path, not imported, so its own directory is not on
    ``sys.path`` and nothing there can be imported from it -- which made two
    parsers that share code impossible to write without copying it.  Three
    details make that work:

    * the module is named after the **file**, not a fixed ``"parser"``, so a
      parser and the sibling it imports do not collide in ``sys.modules``
      (with a fixed name, importing a sibling would overwrite the entry for
      the parser itself);
    * its directory is **appended** to ``sys.path`` -- appended rather than
      prepended, so a parser named ``json.py`` cannot shadow the stdlib;
    * it is registered in ``sys.modules`` **before** execution, so a parser
      importing a sibling that imports back gets the partially-initialised
      module rather than a second, independent copy.
    """
    path = Path(path).resolve()
    # No __pycache__ beside the parser: it sits on a shared filesystem, and
    # every task of an array would race to write the same bytecode there.
    # Compiling a parser each run costs milliseconds.
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Failed to read Python module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    parser_dir = str(path.parent)
    if parser_dir not in sys.path:
        sys.path.append(parser_dir)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _call(parser: ModuleType | None, hook: str, *args: object) -> None:
    if parser is not None and hasattr(parser, hook):
        getattr(parser, hook)(*args)


class LineSplitter:
    """Cut what one pipe delivers into lines, as ``readline()`` on a text pipe would.

    The wrapper used to call ``readline()`` on the pipe itself.  That reads all
    the pipe holds into a buffer and returns one line; ``select()`` watches the
    pipe, not the buffer, so the other lines waited there for the program's
    next write or its exit, however long that took.  A kill of the wrapper in
    that time lost them.  So the wrapper reads the pipe with ``os.read`` and
    hands every complete line on at once.

    The decoder is the one a text pipe uses: the locale's encoding, and
    universal newlines (``\r\n`` and a lone ``\r`` end a line too, and become
    ``\n``), so lines come out exactly as they did.
    """

    def __init__(self) -> None:
        encoding = locale.getpreferredencoding(False)
        self._decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder(encoding)(), translate=True
        )
        # The start of a line whose end has not arrived yet.
        self._partial = ""

    def feed(self, data: bytes) -> list[str]:
        """The lines `data` completes, each with its ``\n``.  Empty `data` is
        the end of the pipe: the last line is then returned even without one."""
        text = self._partial + self._decoder.decode(data, final=not data)
        *lines, self._partial = text.split("\n")
        complete = [line + "\n" for line in lines]
        if not data and self._partial:
            complete.append(self._partial)
            self._partial = ""
        return complete


@dataclass(frozen=True)
class Tee:
    """Where one of the program's streams goes: the terminal, the run dir, the parser."""

    lines: LineSplitter
    #: The wrapper's own stdout or stderr: the Slurm log, or the terminal.
    terminal: IO[str]
    #: The run dir's ``stdout`` or ``stderr``, with ``--redir``.
    file: IO[bytes] | None
    #: The parser hook each line is passed to.
    hook: str

    def feed(self, data: bytes, ctx: Context, parser: ModuleType | None) -> None:
        """Pass on every line `data` completes (`LineSplitter.feed`)."""
        for line in self.lines.feed(data):
            self.terminal.write(line)
            self.terminal.flush()
            if self.file is not None:
                self.file.write(line.encode())
                self.file.flush()  # see the module docstring
            _call(parser, self.hook, ctx, line.rstrip("\n"))


def run_live(ctx: Context, parser: ModuleType | None, cmd: list[str], redir: bool) -> int:
    files = contextlib.ExitStack()
    stdout_f = stderr_f = None
    if redir:
        stdout_f = files.enter_context((ctx.run_dir / "stdout").open("wb"))
        stderr_f = files.enter_context((ctx.run_dir / "stderr").open("wb"))

    proc: subprocess.Popen[bytes] | None = None
    forwarded: dict[str, int] = {}

    def forward(signum: int, _frame: FrameType | None = None) -> None:
        """Pass the scheduler's signal to the child, then let it die.

        SIGTERM comes from the local runner, to the task's process group, or
        under Slurm from `run_one`, which passes Slurm's on to the same group.
        Without this the child keeps running while the wrapper exits, so the
        run's last events are lost and the task looks like it vanished.
        """
        forwarded["signal"] = ctx.killed_by = signum
        ctx.emit({"type": "meta", "signal": signum})
        if proc is not None and proc.poll() is None:
            proc.send_signal(signum)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGXCPU):
        # Not all platforms have SIGXCPU.
        with contextlib.suppress(ValueError, AttributeError, OSError):
            signal.signal(sig, forward)

    try:
        # Binary pipes, read with os.read: see `LineSplitter`.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _call(parser, "on_start", ctx)

        # Both are PIPEs, so neither is None; the assert is for the type
        # checker's benefit and costs nothing at runtime.
        assert proc.stdout is not None  # noqa: S101 -- see above
        assert proc.stderr is not None  # noqa: S101 -- see above
        out_stream, err_stream = proc.stdout, proc.stderr
        files.callback(out_stream.close)
        files.callback(err_stream.close)
        tees = {
            out_stream.fileno(): Tee(LineSplitter(), sys.stdout, stdout_f, "on_stdout"),
            err_stream.fileno(): Tee(LineSplitter(), sys.stderr, stderr_f, "on_stderr"),
        }

        sel = selectors.DefaultSelector()
        sel.register(out_stream, selectors.EVENT_READ)
        sel.register(err_stream, selectors.EVENT_READ)

        # Loop on the selector's own map, never `while True`: `select()` with
        # nothing registered blocks in epoll_wait FOREVER.  The old exit test
        # ran *after* the inner loop and also required `proc.poll()` to have
        # observed the exit, so whenever both pipes reached EOF before the
        # child was reaped -- routine, and measured at two runs in three for a
        # fast command -- the next `select()` never returned.  The task then
        # burned its entire walltime doing nothing and lost its exit event,
        # and it could not even be killed with SIGTERM, since the handler
        # below forwards the signal to a child that is already gone.
        while sel.get_map():
            for key, _ in sel.select():
                # Whatever the pipe holds, up to 64 KiB (the pipe's default
                # capacity on Linux); b"" means the program closed it.
                data = os.read(key.fd, 65536)
                if not data:
                    sel.unregister(key.fileobj)
                tees[key.fd].feed(data, ctx, parser)

        # Both pipes are at EOF, so the child has closed them; `wait()` reaps it
        # (and still waits, correctly, if a grandchild held the pipes open).
        code = proc.wait()
        _call(parser, "on_exit", ctx, code)
        ctx.emit(
            {
                "type": "meta",
                "source": "live",
                "exit_code": code,
                **({"killed_by": forwarded["signal"]} if forwarded else {}),
            }
        )
        return code
    finally:
        files.close()


def run_replay(ctx: Context, parser: ModuleType | None) -> None:
    _call(parser, "on_start", ctx)
    for name, hook in (("stdout", "on_stdout"), ("stderr", "on_stderr")):
        path = ctx.run_dir / name
        if not path.exists():
            continue
        with path.open(errors="replace") as fh:
            for line in fh:
                _call(parser, hook, ctx, line.rstrip("\n"))
    _call(parser, "on_exit", ctx, None)
    ctx.emit({"type": "meta", "source": "replay"})


def find_run_dirs(root: Path) -> list[Path]:
    """Run directories sit at ``program/variant/input/<glob-relative path>``, so
    their depth varies with how deep the input glob reached -- a single
    ``iterdir()`` would miss them.  Identify them by content instead."""
    return sorted(
        d
        for d in root.rglob("*")
        if d.is_dir() and ((d / "stdout").exists() or (d / "stderr").exists())
    )


def replay_many(root_dir: str | Path, parser: ModuleType) -> None:
    root = Path(root_dir)
    run_dirs = find_run_dirs(root)
    if not run_dirs:
        print(f"[replay] no run directories under {root}", file=sys.stderr)
    for run_dir in run_dirs:
        print(f"[replay] {run_dir}")
        ctx = Context(run_dir, [])
        try:
            run_replay(ctx, parser)
        except Exception as e:  # one bad run must not stop the sweep
            print(f"[error] {run_dir}: {e}", file=sys.stderr)
        finally:
            ctx.close()


def dump_metadata(ctx: Context, output_envs: bool = False) -> None:
    (ctx.run_dir / "argv.json").write_text(json.dumps(ctx.argv, indent=2))
    if output_envs:
        with (ctx.run_dir / "env.txt").open("w") as f:
            for k, v in sorted(os.environ.items()):
                f.write(f"{k}={v}\n")


#: How long one ``nvidia-smi`` may take: it can hang on a sick GPU, and the
#: program waits for it.
NVIDIA_SMI_TIMEOUT_S = 10
GPU_QUERY = ["nvidia-smi", "--query-gpu=name,uuid", "--format=csv,noheader"]


def visible_gpus() -> list[dict[str, str]] | None:
    """The GPUs ``nvidia-smi`` shows this run, ``name`` and ``uuid``; None if it
    could not say, which never stops the run.

    By UUID, not index: inside a job the index starts at 0 whichever card it is
    (DelftBlue, 2026-12-30: ``SLURM_JOB_GPUS=3``, ``CUDA_VISIBLE_DEVICES=0``).
    Where Slurm confines a job to its devices these are the run's own; on a
    machine that does not, they are every GPU there.
    """
    why = ""
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            r = subprocess.run(
                GPU_QUERY,
                capture_output=True,
                text=True,
                timeout=NVIDIA_SMI_TIMEOUT_S,
                check=False,
            )
        except FileNotFoundError:
            why = "nvidia-smi not found"
            break
        except (OSError, subprocess.TimeoutExpired) as e:
            why = repr(e)
        else:
            if r.returncode == 0:
                rows = [line.rsplit(",", 1) for line in r.stdout.splitlines() if "," in line]
                return [{"name": name.strip(), "uuid": uuid.strip()} for name, uuid in rows]
            why = f"exit {r.returncode}: {(r.stderr or r.stdout).strip()}"
        if attempt < READ_ATTEMPTS:
            time.sleep(READ_PAUSE_S)
    print(f"scut-wrap: not recording the GPU: {why}", file=sys.stderr)
    return None


def clear_outcome(run_dir: Path, products: Iterable[str]) -> None:
    """Remove the previous run's sentinel and products before this one starts.

    A stale ``outcome.json`` would vouch for a run that has not finished.
    Unlinking the products (rather than letting the program truncate them)
    also leaves any hard link ``scut collect`` made to the old file intact.
    """
    for name in (OUTCOME_FILE, *products):
        (run_dir / name).unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


@dataclass(frozen=True)
class Unreadable:
    """Something the wrapper needed to read and could not, after `READ_ATTEMPTS`."""

    #: The dependency, product or file: ``halt-file`` for the campaign's halt file.
    name: str
    path: str
    #: ``repr`` of the last error.
    error: str

    def to_json(self) -> dict[str, str]:
        return {"name": self.name, "path": self.path, "error": self.error}


def read_with_retries(path: Path, read: Callable[[Path], T]) -> T:
    """``read(path)``, tried again after an ``OSError``; the last one is raised.

    A missing file (``FileNotFoundError``) is raised at once: that is an answer,
    not a failure to get one.
    """
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            return read(path)
        except FileNotFoundError:  # noqa: PERF203 -- a retry loop is a try in a loop
            raise
        except OSError as e:
            if attempt == READ_ATTEMPTS:
                raise
            print(
                f"scut-wrap: cannot read {path} (try {attempt} of {READ_ATTEMPTS}): {e!r}",
                file=sys.stderr,
            )
            time.sleep(READ_PAUSE_S)
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class FileChecks:
    """What `changed_files` found out about the expected files."""

    #: Files whose content differs or that are gone, as ``HALTED.json`` lists them.
    changed: list[dict[str, Any]]
    #: Files that could not be read: no verdict either way, so not a change.
    unreadable: list[Unreadable]


def _check_one(e: Expected) -> dict[str, Any] | Unreadable | None:
    """One expected file: its change record, `Unreadable`, or None if unchanged."""
    found: str | None
    try:
        found = read_with_retries(Path(e.path), _sha256)
    except FileNotFoundError:
        found = None
    except OSError as err:
        return Unreadable(e.name, e.path, repr(err))
    if found == e.sha256:
        return None
    return {"dependency": e.name, "path": e.path, "expected": e.sha256, "found": found}


def changed_files(expected: Iterable[Expected]) -> FileChecks:
    """Hash the expected files again.  A missing file is changed (``found`` None);
    one that cannot be read, after retries, is neither changed nor unchanged."""
    results = [_check_one(e) for e in expected]
    return FileChecks(
        changed=[r for r in results if isinstance(r, dict)],
        unreadable=[r for r in results if isinstance(r, Unreadable)],
    )


def create_halt(
    halt_file: Path,
    changed: list[dict[str, Any]],
    *,
    when: str,
    task_id: str | None,
    run_dir: Path,
) -> bool:
    """Halt the campaign, unless another run already has.  -> whether this one did.

    `when` is ``start`` (nothing ran) or ``end`` (it changed during the run).
    The record is complete before it has its name, so a reader never sees half
    of it, and the hard link fails if the name is taken: the first run to
    notice wins, on NFS too.
    """
    node = socket.gethostname()
    record = {
        "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "node": node,
        "task": task_id,
        "run_dir": str(run_dir),
        "when": when,
        "changed": changed,
    }
    tmp = halt_file.with_name(f".{halt_file.name}.{node}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, indent=2))
    try:
        os.link(tmp, halt_file)
    except FileExistsError:
        return False
    finally:
        tmp.unlink()
    return True


def _report_changed(changed: list[dict[str, Any]], halt_file: Path | None) -> None:
    for c in changed:
        print(
            f"scut-wrap: {c['dependency']} changed: {c['path']} should have sha256 "
            f"{c['expected'][:12]}, has {(c['found'] or 'nothing')[:12]}",
            file=sys.stderr,
        )
    if halt_file is not None:
        print(f"scut-wrap: halting the campaign ({halt_file})", file=sys.stderr)


def restart_count() -> int:
    """How many times Slurm has restarted this job: ``SLURM_RESTART_COUNT``.

    0 when it is unset (a first run, or no Slurm) or not a number: the
    variable is only read to say that a run is not the first, so one that
    cannot be read must not stop the run.
    """
    try:
        return max(int(os.environ.get("SLURM_RESTART_COUNT", "0")), 0)
    except ValueError:
        return 0


def _publish_outcome(run_dir: Path, outcome: dict[str, Any]) -> None:
    # A requeued array task (preemption, ``scontrol requeue``) runs again in the
    # same run dir; this says so, in the record of the attempt that finished.
    # Only when above 0, so the outcome of a run that was never restarted is
    # what it always was.
    restarts = restart_count()
    if restarts:
        outcome["restarts"] = restarts
    tmp = run_dir / (OUTCOME_FILE + ".tmp")
    tmp.write_text(json.dumps(outcome, indent=2))
    tmp.replace(run_dir / OUTCOME_FILE)


def _product(p: Path) -> dict[str, Any] | None:
    """A product's size and sha256, or None if it is not there."""
    return {"size": p.stat().st_size, "sha256": _sha256(p)} if p.is_file() else None


def write_outcome(
    run_dir: Path,
    code: int,
    killed_by: int | None,
    products: Iterable[str],
    *,
    checked: Iterable[Expected] = (),
    changed: list[dict[str, Any]] | None = None,
    started_at_us: int | None = None,
    program: Context | None = None,
    unreadable: Iterable[Unreadable] = (),
    gpus: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Check the products and write ``outcome.json``, last and atomically.

    `unreadable` are what could not be read, with any product that cannot be:
    the run then exits `UNREADABLE_EXIT` (``exit_code``, the program's own
    being kept as ``program_exit_code``) and is not ``produced``, unless it is
    a halt, whose ``exit_code`` stays the program's.

    `checked` are the files found unchanged at the start, recorded as the
    fingerprints the run ran with; `changed`, those that differed at the end,
    which make the run not ``produced``.

    `started_at_us` is when the wrapper started, and `program` says when the
    program started and exited.  Slurm's elapsed time covers the wrapper, and
    the wrapper hashes every expected file before and after the program; these
    keep that time apart from the program's, which is what an experiment
    measures.  All four times are integer microseconds (see `now_us`).

    ``host`` and the times say where and for how long it ran, so a viewer can
    show both (and which inputs ran every arm on one node) without asking
    ``sacct`` about every finished task.
    """
    finished_us = now_us()
    found: dict[str, dict[str, Any] | None] = {}
    cannot_read = list(unreadable)
    for name in products:
        p = run_dir / name
        try:
            found[name] = read_with_retries(p, _product)
        except OSError as e:
            found[name] = None
            cannot_read.append(Unreadable(name, str(p), repr(e)))
    gave_up = bool(cannot_read) and not changed
    outcome: dict[str, Any] = {
        "exit_code": UNREADABLE_EXIT if gave_up else code,
        "signal": killed_by,
        "finished_at_us": finished_us,
        "host": socket.gethostname(),
        "products": found,
        "produced": (
            code == 0
            and killed_by is None
            and not changed
            and not cannot_read
            and all(v is not None and v["size"] > 0 for v in found.values())
        ),
    }
    if cannot_read:
        outcome["unreadable"] = [u.to_json() for u in cannot_read]
    if gave_up:
        outcome["program_exit_code"] = code
    if started_at_us is not None:
        outcome["started_at_us"] = started_at_us
    if program is not None:
        outcome["program_started_at_us"] = program.program_started_at_us
        outcome["program_exited_at_us"] = program.program_exited_at_us
    if gpus is not None:
        outcome["gpus"] = gpus
    dependencies = {e.name: {"path": e.path, "sha256": e.sha256} for e in checked}
    if dependencies:
        outcome["dependencies"] = dependencies
    if changed:
        outcome["dependency_changed"] = changed
    _publish_outcome(run_dir, outcome)
    return outcome


def write_halted_outcome(run_dir: Path, started_at_us: int | None = None) -> dict[str, Any]:
    """``outcome.json`` for a run that did not start because of a halt; the
    times as in `write_outcome`."""
    finished_us = now_us()
    outcome: dict[str, Any] = {
        "exit_code": None,
        "signal": None,
        "finished_at_us": finished_us,
        "products": {},
        "produced": False,
        "halted": True,
    }
    if started_at_us is not None:
        outcome["started_at_us"] = started_at_us
    run_dir.mkdir(parents=True, exist_ok=True)
    _publish_outcome(run_dir, outcome)
    return outcome


def write_skipped_outcome(run_dir: Path, reason: str) -> dict[str, Any]:
    """``outcome.json`` for a run that was decided not to start, and says why.

    For the postprocess hook (`scut.postprocess`), which a campaign that was
    cancelled has no use for.  Not ``halted``: a halt puts a task back to
    ``pending``, and the hook is not a task.  The times as in `write_outcome`.
    """
    outcome: dict[str, Any] = {
        "exit_code": None,
        "signal": None,
        "finished_at_us": now_us(),
        "products": {},
        "produced": False,
        "skipped": reason,
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    _publish_outcome(run_dir, outcome)
    return outcome


def write_summary_only_outcome(run_dir: Path) -> dict[str, Any]:
    """``outcome.json`` for a postprocess generation with no command to run: the
    summary was all of it.  Its end, so a runner and ``scut status`` can tell
    it has ended; exit code 0, as nothing failed.  The times as in `write_outcome`.
    """
    outcome: dict[str, Any] = {
        "exit_code": 0,
        "signal": None,
        "finished_at_us": now_us(),
        "products": {},
        "produced": False,
        "summary_only": True,
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    _publish_outcome(run_dir, outcome)
    return outcome


def write_unstarted_outcome(run_dir: Path, code: int, python: str) -> dict[str, Any]:
    """The outcome of a run whose wrapper ended before it recorded anything, as
    written by whoever started it: without one the task would stay
    ``submitted`` for good.  `python` is the interpreter that was to run it."""
    outcome: dict[str, Any] = {
        "exit_code": code,
        "signal": -code if code < 0 else None,
        "finished_at_us": now_us(),
        "host": socket.gethostname(),
        "products": {},
        "produced": False,
        "wrapper_never_started": python,
    }
    _publish_outcome(run_dir, outcome)
    return outcome


def _give_up(run_dir: Path, unreadable: list[Unreadable], started_at_us: int) -> int:
    """Before the program: something needed could not be read, so the run does not
    start.  Not a halt (see the module docstring): the task fails."""
    for u in unreadable:
        print(
            f"scut-wrap: cannot read {u.path} ({u.name}), so not starting: {u.error}",
            file=sys.stderr,
        )
    write_outcome(
        run_dir, UNREADABLE_EXIT, None, [], started_at_us=started_at_us, unreadable=unreadable
    )
    return UNREADABLE_EXIT


def build_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scut-wrap")
    sub = parser.add_subparsers(dest="mode", required=True)

    run_p = sub.add_parser("run")
    run_p.add_argument("--parser")
    run_p.add_argument("--redir", action="store_true")
    run_p.add_argument("--output-envs", action="store_true")
    run_p.add_argument(
        "--record-gpus", action="store_true", help="note the run's GPUs in outcome.json"
    )
    run_p.add_argument("--run-dir", default=None)
    run_p.add_argument(
        "--product",
        dest="products",
        action="append",
        default=[],
        help="a file the run must leave in its run dir (repeatable)",
    )
    run_p.add_argument(
        "--expect-file",
        dest="expect_files",
        nargs=3,
        action="append",
        default=[],
        metavar=("NAME", "PATH", "SHA256"),
        help="halt unless PATH has this sha256, before and after the run (repeatable)",
    )
    run_p.add_argument("--halt-file", help="the campaign's HALTED.json; see the module docstring")
    run_p.add_argument("--task-id", help="the task's id, for the halt record")
    run_p.add_argument("cmd", nargs=argparse.REMAINDER)

    replay_p = sub.add_parser("replay")
    replay_p.add_argument("--parser", required=True)
    replay_p.add_argument("--run-dir")
    replay_p.add_argument("--root", help="Replay all runs in a directory")
    return parser


def _refuse_to_start(
    args: argparse.Namespace,
    expected: list[Expected],
    halt_file: Path | None,
    run_dir: Path,
    started_at_us: int,
) -> int | None:
    """Before the program: the exit code of a run that must not start, or None.

    See "Halting" above: a halted campaign, a change, or something that cannot
    be read (which is not a halt).
    """
    if halt_file is not None:
        try:
            halted = read_with_retries(halt_file, Path.exists)
        except OSError as e:
            unreadable = [Unreadable("halt-file", str(halt_file), repr(e))]
            return _give_up(run_dir, unreadable, started_at_us)
        if halted:
            print(f"scut-wrap: the campaign is halted ({halt_file}); not starting", file=sys.stderr)
            write_halted_outcome(run_dir, started_at_us)
            return HALT_EXIT
    checks = changed_files(expected)
    if checks.changed:  # a certain change outweighs a file that cannot be read
        _report_changed(checks.changed, halt_file)
        if halt_file is not None:
            create_halt(
                halt_file, checks.changed, when="start", task_id=args.task_id, run_dir=run_dir
            )
        write_halted_outcome(run_dir, started_at_us)
        return HALT_EXIT
    if checks.unreadable:
        return _give_up(run_dir, checks.unreadable, started_at_us)
    return None


def _run(args: argparse.Namespace) -> int:
    cmd = args.cmd
    if cmd and cmd[0] == "--":  # `-- cmd ...` is how scut submit passes it
        cmd = cmd[1:]
    if not cmd:
        print("scut-wrap: no command given", file=sys.stderr)
        return 2
    started_at_us = now_us()
    run_dir = Path(args.run_dir or os.environ.get("EXPERIMENT_RUN_DIR", Path.cwd()))
    run_dir.mkdir(parents=True, exist_ok=True)
    clear_outcome(run_dir, args.products)
    expected = [Expected(*e) for e in args.expect_files]
    halt_file = Path(args.halt_file) if args.halt_file else None

    # Before anything else, and before the program: see "Halting" above.
    refused = _refuse_to_start(args, expected, halt_file, run_dir, started_at_us)
    if refused is not None:
        return refused

    ctx = Context(run_dir, cmd)
    dump_metadata(ctx, output_envs=args.output_envs)
    parser_mod = load_parser(args.parser) if args.parser else None
    gpus = visible_gpus() if args.record_gpus else None  # not in the program's time
    ctx.program_started_at_us = now_us()
    try:
        code = run_live(ctx, parser_mod, cmd, redir=args.redir)
    finally:
        ctx.program_exited_at_us = now_us()
        ctx.close()
    checks = changed_files(expected)
    changed = checks.changed
    if changed:
        _report_changed(changed, halt_file)
        if halt_file is not None:
            create_halt(halt_file, changed, when="end", task_id=args.task_id, run_dir=run_dir)
    # After everything else is closed: the sentinel is the last write.
    outcome = write_outcome(
        run_dir,
        code,
        ctx.killed_by,
        args.products,
        checked=expected,
        changed=changed,
        started_at_us=started_at_us,
        program=ctx,
        unreadable=checks.unreadable,
        gpus=gpus,
    )
    if changed:
        return HALT_EXIT
    return UNREADABLE_EXIT if outcome.get("unreadable") else code


def main(argv: list[str] | None = None) -> int:
    args = build_argparser().parse_args(argv)

    if args.mode == "run":
        return _run(args)

    parser_mod = load_parser(args.parser)
    if args.root:
        replay_many(args.root, parser_mod)
    else:
        ctx = Context(Path(args.run_dir), [])
        try:
            run_replay(ctx, parser_mod)
        finally:
            ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
