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

    stdout, stderr        the raw streams (with ``--redir``)
    events/events-<ts>.jsonl   one JSON object per event, **flushed per line**
    argv.json             exactly what was run
    env.txt               the environment (with ``--output-envs``)
    outcome.json          written last, after exit: exit code, signal, products,
                          host, start and end time

The flush is not incidental: the runs you most want to inspect are the ones
killed at the wall clock, and an unflushed buffer is exactly what you lose.

``outcome.json`` is the run's sentinel.  It is removed when a run starts and
written atomically once it has exited, so its presence means "this run
finished", and its ``produced`` field means "exited 0, unsignalled, and left
every declared ``--product`` non-empty in the run dir".  A killed run is never
``produced``, whatever it left lying around, which is why programs need no
write-to-temp-then-rename of their own.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import selectors
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from types import FrameType, ModuleType
from typing import IO, Any, Protocol

OUTCOME_FILE = "outcome.json"


class Context:
    """What a parser is handed: the run directory, and a way to emit events."""

    def __init__(self, run_dir: str | Path, argv: list[str]) -> None:
        self.run_dir = Path(run_dir)
        self.argv = argv
        self.start_time = time.time()
        self.events_path = self._init_events_file()
        # Scratch space for a stateful parser, which sets it in ``on_start``.
        #
        # It belongs here rather than at module level because a Context is built
        # once per run, while the parser *module* is loaded once per process and
        # reused across every run of a ``replay --root`` sweep -- state kept on
        # the module would leak from one run into the next.
        self.state: Any = None
        self.killed_by: int | None = None  # the signal forwarded to the child, if any

    def _init_events_file(self) -> IO[str]:
        events_dir = self.run_dir / "events"
        events_dir.mkdir(parents=True, exist_ok=True)
        path = events_dir / f"events-{int(self.start_time)}.jsonl"
        return path.open("a", buffering=1)  # line-buffered: see module docstring

    def emit(self, event: dict[str, Any]) -> None:
        event = dict(event)
        event["_ts"] = time.time()
        self.events_path.write(json.dumps(event) + "\n")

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


def run_live(ctx: Context, parser: ModuleType | None, cmd: list[str], redir: bool) -> int:
    files = contextlib.ExitStack()
    stdout_f = stderr_f = None
    if redir:
        stdout_f = files.enter_context((ctx.run_dir / "stdout").open("wb"))
        stderr_f = files.enter_context((ctx.run_dir / "stderr").open("wb"))

    proc: subprocess.Popen[str] | None = None
    forwarded: dict[str, int] = {}

    def forward(signum: int, _frame: FrameType | None = None) -> None:
        """Pass the scheduler's signal to the child, then let it die.

        Slurm sends SIGTERM (and SIGXCPU near the CPU limit) to the job step.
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
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=1, text=True
        )
        _call(parser, "on_start", ctx)

        # Both are PIPEs, so neither is None; the assert is for the type
        # checker's benefit and costs nothing at runtime.
        assert proc.stdout is not None  # noqa: S101 -- see above
        assert proc.stderr is not None  # noqa: S101 -- see above
        out_stream, err_stream = proc.stdout, proc.stderr
        files.callback(out_stream.close)
        files.callback(err_stream.close)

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
                # The registered object itself, typed: `key.fileobj` is not.
                stream = out_stream if key.fileobj is out_stream else err_stream
                line = stream.readline()
                if not line:
                    sel.unregister(stream)
                    continue
                if stream is out_stream:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                    if stdout_f:
                        stdout_f.write(line.encode())
                    _call(parser, "on_stdout", ctx, line.rstrip("\n"))
                else:
                    sys.stderr.write(line)
                    sys.stderr.flush()
                    if stderr_f:
                        stderr_f.write(line.encode())
                    _call(parser, "on_stderr", ctx, line.rstrip("\n"))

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


def write_outcome(
    run_dir: Path,
    code: int,
    killed_by: int | None,
    products: Iterable[str],
    started_at: float | None = None,
) -> dict[str, Any]:
    """Check the products and write ``outcome.json``, last and atomically.

    ``host`` and ``started_at`` say where and for how long it ran, so a viewer
    can show both (and which inputs ran every arm on one node) without asking
    ``sacct`` about every finished task.
    """
    found: dict[str, dict[str, Any] | None] = {}
    for name in products:
        p = run_dir / name
        found[name] = {"size": p.stat().st_size, "sha256": _sha256(p)} if p.is_file() else None
    outcome = {
        "exit_code": code,
        "signal": killed_by,
        "started_at": started_at,
        "finished_at": time.time(),
        "host": socket.gethostname(),
        "products": found,
        "produced": (
            code == 0
            and killed_by is None
            and all(v is not None and v["size"] > 0 for v in found.values())
        ),
    }
    tmp = run_dir / (OUTCOME_FILE + ".tmp")
    tmp.write_text(json.dumps(outcome, indent=2))
    tmp.replace(run_dir / OUTCOME_FILE)
    return outcome


def build_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scut-wrap")
    sub = parser.add_subparsers(dest="mode", required=True)

    run_p = sub.add_parser("run")
    run_p.add_argument("--parser")
    run_p.add_argument("--redir", action="store_true")
    run_p.add_argument("--output-envs", action="store_true")
    run_p.add_argument("--run-dir", default=None)
    run_p.add_argument(
        "--product",
        dest="products",
        action="append",
        default=[],
        help="a file the run must leave in its run dir (repeatable)",
    )
    run_p.add_argument("cmd", nargs=argparse.REMAINDER)

    replay_p = sub.add_parser("replay")
    replay_p.add_argument("--parser", required=True)
    replay_p.add_argument("--run-dir")
    replay_p.add_argument("--root", help="Replay all runs in a directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_argparser().parse_args(argv)

    if args.mode == "run":
        cmd = args.cmd
        if cmd and cmd[0] == "--":  # `-- cmd ...` is how scut submit passes it
            cmd = cmd[1:]
        if not cmd:
            print("scut-wrap: no command given", file=sys.stderr)
            return 2
        run_dir = Path(args.run_dir or os.environ.get("EXPERIMENT_RUN_DIR", Path.cwd()))
        run_dir.mkdir(parents=True, exist_ok=True)
        clear_outcome(run_dir, args.products)
        ctx = Context(run_dir, cmd)
        dump_metadata(ctx, output_envs=args.output_envs)
        parser_mod = load_parser(args.parser) if args.parser else None
        try:
            code = run_live(ctx, parser_mod, cmd, redir=args.redir)
        finally:
            ctx.close()
        # After everything else is closed: the sentinel is the last write.
        write_outcome(run_dir, code, ctx.killed_by, args.products, ctx.start_time)
        return code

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
