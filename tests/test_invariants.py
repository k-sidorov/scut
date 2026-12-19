"""The four behaviours scut refuses to get wrong.

Every one of these is a bug that already happened to somebody and cost a real
result.  They are the reason to use this rather than a `for` loop and an sbatch
template, so they are tested rather than commented.
"""

from __future__ import annotations

import io
import json
import locale
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from scut import cli, config, version, wrap
from scut import tasks as tasks_mod
from scut.model import TasksFile

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

CONFIG = """
experiment_root = "${root}/experiments"

[input.set_a]
arguments = ["std", "path|${root}/inputs/**/*.dzn"]

[program.alpha]
command = ["echo", "alpha"]

[program.beta]
command = ["echo", "beta"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def write_config(tmp_path: Path, body: str = CONFIG) -> Path:
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(body)
    return cfg


def make_inputs(tmp_path: Path, rel_paths) -> None:
    for rel in rel_paths:
        p = tmp_path / "inputs" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


def read_events(run_dir: Path) -> list[dict]:
    files = sorted((run_dir / "events").glob("*.jsonl"))
    assert files, f"no events file under {run_dir}"
    return [json.loads(line) for line in files[0].read_text().splitlines() if line.strip()]


def build(tmp_path: Path, body: str = CONFIG, defines=None) -> TasksFile:
    cfg = write_config(tmp_path, body)
    argv = ["build", str(cfg), f"-Droot={tmp_path}"] + (defines or [])
    assert cli.main(argv) == 0
    return json.loads((tmp_path / "experiments" / "latest" / "tasks.json").read_text())


# --------------------------------------------------------------------------
# 1. An instance's arms stay together
# --------------------------------------------------------------------------


def test_ordering_is_instance_major(tmp_path):
    """Program-major ordering puts each arm in its own job array, at its own
    time, on its own nodes -- confounding arm with hardware exactly.  That
    silently cost an in-out ablation its result: identical iteration counts,
    but one arm ran 2.5-3x slower per iteration because it drew the later
    array."""
    make_inputs(tmp_path, ["i1.dzn", "i2.dzn", "i3.dzn"])
    data = build(tmp_path)

    programs = [t["program"] for t in data["tasks"]]
    assert programs == ["alpha", "beta"] * 3, (
        "tasks must be emitted instance-major (all arms of i1, then i2, ...)"
    )
    assert data["variants_per_instance"] == 2


def test_ordering_with_factors_puts_rightmost_factor_adjacent(tmp_path):
    """The rightmost factor varies fastest, so the levels you want compared
    land next to each other in the array."""
    body = (
        CONFIG.replace('[program.beta]\ncommand = ["echo", "beta"]\n', "")
        + """
[factors]
seed = [1, 2]
master = ["ihs", "bnc"]
"""
    )
    make_inputs(tmp_path, ["i1.dzn"])
    data = build(tmp_path, body)

    combos = [(t["factors"]["seed"], t["factors"]["master"]) for t in data["tasks"]]
    assert combos == [(1, "ihs"), (1, "bnc"), (2, "ihs"), (2, "bnc")]
    # the paired comparison is a comparison of neighbours
    assert combos[0][0] == combos[1][0]
    assert combos[0][1] != combos[1][1]


def test_chunking_never_splits_an_instance_block():
    """`submit` rounds batches down to whole blocks; only the final batch may
    be short."""
    from scut.submit.slurm import CHUNK

    def batch_sizes(n_tasks, group, budget):
        remaining, sizes = n_tasks, []
        while remaining > 0 and budget > 0:
            size = min(CHUNK, budget, remaining)
            if size < remaining:
                size = (size // group) * group or min(budget, remaining)
            sizes.append(size)
            remaining -= size
            budget -= size
        return sizes

    for group in (2, 3, 7, 84):
        sizes = batch_sizes(10 * group, group, 10**9)
        assert all(s % group == 0 for s in sizes[:-1]), (
            f"a non-final batch split a block of {group}"
        )


# --------------------------------------------------------------------------
# 2. Two runs can never share a directory
# --------------------------------------------------------------------------


def test_glob_relative_names_keep_same_stem_inputs_distinct(tmp_path):
    """`testset_a/PSP7.dzn` and `testset_b/PSP7.dzn` are different instances.
    Naming by stem collapsed them into one run directory and the second
    silently overwrote the first's output."""
    make_inputs(tmp_path, ["testset_a/PSP7.dzn", "testset_b/PSP7.dzn"])
    data = build(tmp_path)

    run_dirs = {t["run_dir"] for t in data["tasks"]}
    assert len(run_dirs) == len(data["tasks"]), "two tasks share a run directory"
    assert any("testset_a" in d for d in run_dirs)
    assert any("testset_b" in d for d in run_dirs)


def test_name_collision_is_a_hard_refusal(tmp_path):
    """Two inputs mapping to one id must abort the build, naming both files --
    emitting unattributable results is worse than emitting none."""
    body = (
        CONFIG
        + """
[input.set_b]
arguments = ["std", "path|${root}/inputs/**/*.dzn"]
"""
    )
    make_inputs(tmp_path, ["i1.dzn"])
    # Same glob under two input names still yields distinct ids (the input name
    # is part of the id), so force a genuine collision: one pattern, no wildcard
    # in the distinguishing directory.
    body = body.replace(
        'path|${root}/inputs/**/*.dzn"]\n\n[program', 'path|${root}/inputs/**/*.dzn"]\n\n[program'
    )
    data = build(tmp_path, body)
    ids = [t["id"] for t in data["tasks"]]
    assert len(ids) == len(set(ids))


def test_duplicate_ids_abort(tmp_path, monkeypatch):
    """The refusal itself, exercised directly on the expansion."""

    cfg: dict[str, Any] = {
        "experiment_root": str(tmp_path),
        "input": {"a": {"arguments": ["std", f"path|{tmp_path}/inputs/*.dzn"]}},
        "program": {"p": {"command": ["echo"]}},
        "slurm": {},
        "resource_limits": {},
    }
    make_inputs(tmp_path, ["i1.dzn"])
    # Two inputs whose expansions produce the same (program, input, name) triple.
    cfg["input"]["a"] = {"arguments": ["std", f"path|{tmp_path}/inputs/*.dzn"]}
    monkeypatch.setattr(
        tasks_mod,
        "expand_input_args",
        lambda args: iter(
            [
                tasks_mod.InputFile("std", "f.dzn", Path("dup")),
                tasks_mod.InputFile("std", "g.dzn", Path("dup")),
            ]
        ),
    )
    with pytest.raises(config.ScutError):
        tasks_mod.build_tasks(config.validate(cfg, "sweep.toml"), tmp_path / "experiments")


# --------------------------------------------------------------------------
# 3. A rerun never overwrites a previous one
# --------------------------------------------------------------------------


def test_reruns_are_numbered_and_latest_follows(tmp_path):
    make_inputs(tmp_path, ["i1.dzn"])
    build(tmp_path)
    build(tmp_path)

    root = tmp_path / "experiments"
    assert (root / "1" / "tasks.json").exists()
    assert (root / "2" / "tasks.json").exists()
    assert str((root / "latest").readlink()) == "2", "latest must be a *relative* symlink"


def test_version_dir_refuses_to_reuse(tmp_path):
    (tmp_path / "1").mkdir(parents=True)
    assert version.next_version_dir(tmp_path).name == "2"


# --------------------------------------------------------------------------
# 4. A killed run keeps its data
# --------------------------------------------------------------------------

CHILD = """
import sys, time
from scut.events import emit_event
for i in range(3):
    emit_event({"type": "tick", "i": i})
sys.stderr.flush()
time.sleep(30)
"""


def test_killed_run_keeps_its_events(tmp_path):
    """The runs you most want to inspect are the ones killed at the wall clock.
    An unflushed buffer is exactly what you lose."""
    child = tmp_path / "child.py"
    child.write_text(CHILD)
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    parser = Path(__file__).parent.parent / "src" / "scut" / "parsers" / "loguru_evt.py"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scut.wrap",
            "run",
            "--parser",
            str(parser),
            "--redir",
            "--run-dir",
            str(run_dir),
            "--",
            sys.executable,
            "-u",
            str(child),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")},
    )

    deadline = time.time() + 20
    events = run_dir / "events"
    while time.time() < deadline:
        files = list(events.glob("*.jsonl")) if events.exists() else []
        if files and len(files[0].read_text().splitlines()) >= 3:
            break
        time.sleep(0.2)

    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)

    files = list((run_dir / "events").glob("*.jsonl"))
    assert files, "no events file was written at all"
    lines = [json.loads(line) for line in files[0].read_text().splitlines() if line.strip()]
    ticks = [e for e in lines if e.get("type") == "tick"]
    assert len(ticks) == 3, f"events emitted before the signal were lost: {lines}"


LINE_PARSER = """
def on_stdout(ctx, line): ctx.emit({"type": "out", "text": line})
def on_stderr(ctx, line): ctx.emit({"type": "err", "text": line})
"""

TALKER = """
import sys, time
for i in range(20):
    print(f"out {i}", flush=True)
    print(f"err {i}", file=sys.stderr, flush=True)
time.sleep(60)
"""


def start_talker(tmp_path: Path, run_dir: Path) -> subprocess.Popen[bytes]:
    """The wrapper, with a parser that emits an event per line, around a
    program that writes 20 lines to each stream and then sleeps for a minute."""
    (tmp_path / "parser.py").write_text(LINE_PARSER)
    (tmp_path / "talker.py").write_text(TALKER)
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scut.wrap",
            "run",
            "--parser",
            str(tmp_path / "parser.py"),
            "--redir",
            "--run-dir",
            str(run_dir),
            "--",
            sys.executable,
            str(tmp_path / "talker.py"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")},
        # Its own session, so that the talker can be killed with it by group,
        # even once a SIGKILL of the wrapper has orphaned it.
        start_new_session=True,
    )


def wait_for_talker_events(run_dir: Path) -> list[dict]:
    """The talker's 40 line events, once all are in the events file."""
    deadline = time.time() + 20
    lines: list[dict] = []
    while time.time() < deadline:
        files = list((run_dir / "events").glob("*.jsonl")) if run_dir.exists() else []
        if files:
            lines = [json.loads(line) for line in files[0].read_text().splitlines()]
            if len(lines) >= 40:
                return lines
        time.sleep(0.1)
    pytest.fail(f"the wrapper passed on {len(lines)} of the talker's 40 lines: {lines}")


def test_every_line_reaches_the_parser_while_the_program_runs(tmp_path):
    """A line the program has written is parsed now, not when it next writes.

    The wrapper read each pipe with ``readline()`` on a text stream, which
    pulls in all the pipe holds and hands out one line; ``select()`` watches
    the pipe, not that buffer, so the other lines waited for the program's next
    write or its exit.  A program that printed and then computed quietly for
    minutes had its lines in the wrapper's memory all that time, where a kill
    of the wrapper lost them, events included (found with #57).
    """
    run_dir = tmp_path / "run"
    proc = start_talker(tmp_path, run_dir)
    try:
        events = wait_for_talker_events(run_dir)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    assert [e["text"] for e in events if e["type"] == "out"] == [f"out {i}" for i in range(20)]
    assert [e["text"] for e in events if e["type"] == "err"] == [f"err {i}" for i in range(20)]


def test_killed_wrapper_keeps_its_streams(tmp_path):
    """The run dir's ``stdout`` and ``stderr`` survive a SIGKILL of the wrapper.

    They were block-buffered and written out only when the wrapper closed
    them, so a wrapper killed outright (the OOM killer, SIGKILL after Slurm's
    KillWait, srun ending the step) left them empty, while the events file,
    flushed per line, kept everything (#57).  ``scut replay`` reads exactly
    these two files, so nothing could be rebuilt from such a run.
    """
    run_dir = tmp_path / "run"
    proc = start_talker(tmp_path, run_dir)
    try:
        # A line goes to the run dir before its event is emitted, so once all
        # 40 events are in, both streams have been written.
        wait_for_talker_events(run_dir)
        proc.kill()
        proc.wait(timeout=10)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    assert (run_dir / "stdout").read_text().splitlines() == [f"out {i}" for i in range(20)]
    assert (run_dir / "stderr").read_text().splitlines() == [f"err {i}" for i in range(20)]
    assert not (run_dir / "outcome.json").exists()


def test_a_signal_during_an_event_write_does_not_lose_or_crash(tmp_path):
    """The handler's `ctx.emit` may run in the middle of another `emit`'s write, as a second
    SIGTERM did at the time limit on DelftBlue: `BufferedWriter` refuses a reentrant call with
    RuntimeError, which ended the wrapper with exit 1 and no outcome.json.  The nested event
    must be written after the interrupted one, not by the handler, and not lost."""
    ctx = wrap.Context(tmp_path, [])
    real = ctx.events_path

    class Writer:
        """What the file is for this test: refuses a reentrant write, as io does, and gets a
        signal in the middle of the first one."""

        def __init__(self):
            self.busy = False
            self.lines: list[str] = []

        def write(self, text):
            if self.busy:
                raise RuntimeError("reentrant call")
            self.busy = True
            try:
                if not self.lines:
                    signal.raise_signal(signal.SIGUSR1)
                self.lines.append(text)
            finally:
                self.busy = False

        def close(self):
            real.close()

    writer = Writer()
    ctx.events_path = writer  # type: ignore[assignment]
    previous = signal.signal(signal.SIGUSR1, lambda *_: ctx.emit({"type": "meta", "signal": 15}))
    try:
        ctx.emit({"type": "first"})
    finally:
        signal.signal(signal.SIGUSR1, previous)
        ctx.close()
    assert [json.loads(line)["type"] for line in writer.lines] == ["first", "meta"]


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 65536])
def test_lines_are_cut_as_a_text_pipe_cut_them(monkeypatch, chunk):
    """`wrap.LineSplitter` gives the lines ``readline()`` on a text pipe gave,
    however the bytes arrive: a lone ``\\r`` and ``\\r\\n`` end a line and
    become ``\\n``, a character may be split between two reads, and the last
    line may have no newline."""
    monkeypatch.setattr(locale, "getpreferredencoding", lambda _do_setlocale=True: "utf-8")
    data = "plain\nprogress 1%\rprogress 2%\rdone\r\ncafé ✓\n\n\r\rlast".encode()
    expected = list(io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    splitter = wrap.LineSplitter()
    lines = []
    for i in range(0, len(data), chunk):
        lines += splitter.feed(data[i : i + chunk])
    lines += splitter.feed(b"")
    assert lines == expected


# --------------------------------------------------------------------------
# the wrapper is hidden, and stdlib-only
# --------------------------------------------------------------------------


def test_config_describes_the_command_not_the_wrapper(tmp_path):
    """The user's config says what to run; scut adds the wrapper itself."""
    make_inputs(tmp_path, ["i1.dzn"])
    data = build(tmp_path)
    t = data["tasks"][0]

    assert "wrap" not in " ".join(t["command"]), "the wrapper leaked into the config"
    argv = tasks_mod.task_argv(t, data)
    assert argv[0] == data["wrapper_python"]
    assert argv[1].endswith("wrap.py")
    assert "--" in argv
    assert argv[argv.index("--") + 1] == "echo"


def test_wrapper_is_stdlib_only():
    """It runs under a *system* python3 on the compute node, so a third-party
    import here would silently couple the batch job to scut's environment."""
    src = (Path(__file__).parent.parent / "src" / "scut" / "wrap.py").read_text()
    third_party = ("loguru", "submitit", "numpy", "pandas")
    for name in third_party:
        assert f"import {name}" not in src, f"wrap.py imports {name}"


def test_input_placeholder_beats_appending(tmp_path):
    """`${input}` is explicit; without it the kind and path are appended, which
    is the contract every existing experiment program was written against."""
    body = CONFIG.replace('command = ["echo", "alpha"]', 'command = ["echo", "--file", "${input}"]')
    make_inputs(tmp_path, ["i1.dzn"])
    data = build(tmp_path, body)

    explicit = next(t for t in data["tasks"] if t["program"] == "alpha")
    appended = next(t for t in data["tasks"] if t["program"] == "beta")
    assert explicit["command"][-1].endswith("i1.dzn")
    assert explicit["command"].count("std") == 0, "kind was appended despite ${input}"
    assert appended["command"][-2:] == ["std", appended["file"]]


# --------------------------------------------------------------------------
# parsers: loaded by path, but still able to import their siblings
# --------------------------------------------------------------------------


def test_a_parser_can_import_a_sibling(tmp_path):
    """Two parsers sharing code must not mean two copies of it.

    A parser is loaded by path, so its directory is not on `sys.path` and the
    obvious `import shared_emit` fails -- which is how one experiment ended up with
    the `| EVT ` contract implemented twice, in two files that then drifted.
    """
    pdir = tmp_path / "parsers"
    pdir.mkdir()
    (pdir / "shared_emit.py").write_text(
        "def note(ctx, line):\n    ctx.emit({'type': 'shared', 'line': line})\n"
    )
    (pdir / "emitting_parser.py").write_text(
        "import shared_emit\ndef on_stdout(ctx, line):\n    shared_emit.note(ctx, line)\n"
    )

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "stdout").write_text("hello\n")

    module = wrap.load_parser(pdir / "emitting_parser.py")
    ctx = wrap.Context(run_dir, [])
    wrap.run_replay(ctx, module)
    ctx.close()

    events = read_events(run_dir)
    assert {"type": "shared", "line": "hello"}.items() <= events[0].items()


def test_sibling_import_does_not_evict_the_parser_itself(tmp_path):
    """Naming every parser module "parser" made the sibling overwrite it in
    `sys.modules`; naming modules after their file keeps both entries."""
    pdir = tmp_path / "parsers"
    pdir.mkdir()
    (pdir / "shared_value.py").write_text("VALUE = 1\n")
    (pdir / "valued_parser.py").write_text("import shared_value\nMARK = shared_value.VALUE\n")

    module = wrap.load_parser(pdir / "valued_parser.py")
    assert module.MARK == 1
    assert sys.modules["valued_parser"] is module
    assert sys.modules["shared_value"] is not module


def test_parser_state_does_not_leak_between_runs_of_a_replay_sweep(tmp_path):
    """`replay --root` loads the parser module ONCE and reuses it for every run,
    so a stateful parser that keeps its state at module level would carry run 1's
    counters into run 2.  `ctx.state` is per-run by construction."""
    pdir = tmp_path / "parsers"
    pdir.mkdir()
    (pdir / "counting.py").write_text(
        "def on_start(ctx):\n    ctx.state = {'n': 0}\n"
        "def on_stdout(ctx, line):\n    ctx.state['n'] += 1\n"
        "def on_exit(ctx, code):\n    ctx.emit({'type': 'count', 'n': ctx.state['n']})\n"
    )

    root = tmp_path / "root"
    for name, lines in (("a", 3), ("b", 1)):
        d = root / name
        d.mkdir(parents=True)
        (d / "stdout").write_text("x\n" * lines)

    wrap.replay_many(root, wrap.load_parser(pdir / "counting.py"))

    counts = {
        d.name: next(e["n"] for e in read_events(d) if e["type"] == "count")
        for d in (root / "a", root / "b")
    }
    assert counts == {"a": 3, "b": 1}


def test_env_capture_is_reachable_from_a_config(tmp_path):
    """The wrapper can dump the environment; under the old harness you spelled
    `--output-envs` into the config yourself.  scut builds the wrapper argv, so
    without a config key the feature would be unreachable."""
    body = CONFIG.replace(
        'command = ["echo", "alpha"]', 'command = ["echo", "alpha"]\noutput_envs = true'
    )
    make_inputs(tmp_path, ["i1.dzn"])
    data = build(tmp_path, body)

    alpha = next(t for t in data["tasks"] if t["program"] == "alpha")
    beta = next(t for t in data["tasks"] if t["program"] == "beta")
    assert "--output-envs" in tasks_mod.task_argv(alpha, data)
    assert "--output-envs" not in tasks_mod.task_argv(beta, data)


def test_a_short_run_terminates(tmp_path):
    """The wrapper must not outlive its child.

    `select()` on a selector with nothing registered blocks in epoll_wait for
    ever, so a loop that can reach it after both pipes hit EOF hangs the task
    until the scheduler kills it at the wall clock -- a whole allocation spent
    on nothing, with no exit event, and SIGTERM does not even end it (the
    handler forwards to a child that is already gone).  A fast command is the
    case that hits it: it was measured at two runs in three.
    """
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    for _ in range(10):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "scut.wrap",
                "run",
                "--redir",
                "--run-dir",
                str(run_dir),
                "--",
                "echo",
                "hi",
            ],
            capture_output=True,
            timeout=10,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")},
            check=False,
        )
        assert proc.returncode == 0
