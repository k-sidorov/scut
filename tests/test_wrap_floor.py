"""The wrapper under the oldest Python it supports, without scut's environment.

That is how a compute node runs it: its own ``python3``, nothing installed.
The interpreter is ``$SCUT_FLOOR_PYTHON`` (CI's wrapper-floor job sets it), or
whatever ``uv python find`` reports for the floor; skipped if neither exists.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scut.tasks import WRAPPER_FLOOR

SRC = Path(__file__).resolve().parent.parent / "src" / "scut"
FLOOR = ".".join(map(str, WRAPPER_FLOOR))


def _floor_python() -> str | None:
    if os.environ.get("SCUT_FLOOR_PYTHON"):
        return os.environ["SCUT_FLOOR_PYTHON"]
    if shutil.which("uv") is None:
        return None
    r = subprocess.run(
        ["uv", "python", "find", "--no-project", FLOOR],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip() if r.returncode == 0 else None


@pytest.fixture(scope="module")
def floor_python() -> str:
    python = _floor_python()
    if python is None:
        pytest.skip(f"no Python {FLOOR} (set SCUT_FLOOR_PYTHON, or `uv python install {FLOOR}`)")
    version = subprocess.run(
        [python, "-c", "import sys; print(*sys.version_info[:2])"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert tuple(map(int, version)) == WRAPPER_FLOOR, f"{python} is not Python {FLOOR}"
    return python


def test_wrapper_runs_under_the_floor_python(floor_python, tmp_path):
    """A full run: the stock parser, a product, the outcome sentinel."""
    program = (
        "import sys, pathlib; "
        'print(\'2026-01-01 00:00:00.000 | DEBUG    | | EVT {"type": "result"}\', '
        "file=sys.stderr); "
        "pathlib.Path('out.txt').write_text('x')"
    )
    run_dir = tmp_path / "run"
    r = subprocess.run(
        [
            floor_python,
            "-I",  # nothing from the environment: no PYTHONPATH, no user site
            str(SRC / "wrap.py"),
            "run",
            "--parser",
            str(SRC / "parsers" / "loguru_evt.py"),
            "--redir",
            "--output-envs",
            "--run-dir",
            str(run_dir),
            "--product",
            "out.txt",
            "--",
            sys.executable,
            "-c",
            f"import os; os.chdir({str(run_dir)!r}); {program}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    [events_file] = (run_dir / "events").glob("*.jsonl")
    events = [json.loads(line) for line in events_file.read_text().splitlines()]
    assert any(e.get("type") == "result" for e in events), events
    # Every time is integer microseconds, under 3.9 too; none is a float.
    assert all(type(e["_ts_us"]) is int for e in events), events
    [result] = [e for e in events if e.get("type") == "result"]
    assert type(result["log_time_us"]) is int, result
    assert not any(isinstance(v, float) for e in events for v in e.values()), events
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["produced"] is True


def test_replay_runs_under_the_floor_python(floor_python, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "stderr").write_text("2026-01-01 00:00:00.000 | WARNING  | something odd\n")
    r = subprocess.run(
        [
            floor_python,
            "-I",
            str(SRC / "wrap.py"),
            "replay",
            "--parser",
            str(SRC / "parsers" / "loguru_evt.py"),
            "--run-dir",
            str(run_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    [events_file] = (run_dir / "events").glob("*.jsonl")
    assert '"level": "WARNING"' in events_file.read_text()


def _wrap_checked(floor_python: str, tmp_path: Path, program: str) -> subprocess.CompletedProcess:
    """A run that expects ``solver.bin`` to hold b"v1", and may halt the campaign."""
    dep = tmp_path / "solver.bin"
    return subprocess.run(
        [
            floor_python,
            "-I",
            str(SRC / "wrap.py"),
            "run",
            "--run-dir",
            str(tmp_path / "run"),
            "--halt-file",
            str(tmp_path / "HALTED.json"),
            "--task-id",
            "t0",
            "--expect-file",
            "solver",
            str(dep),
            hashlib.sha256(b"v1").hexdigest(),
            "--",
            sys.executable,
            "-c",
            program,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_halt_checks_run_under_the_floor_python(floor_python, tmp_path):
    dep = tmp_path / "solver.bin"
    dep.write_bytes(b"v2")
    started = tmp_path / "started"
    r = _wrap_checked(floor_python, tmp_path, f"open({str(started)!r}, 'w')")
    assert r.returncode == 75, r.stderr
    assert not started.exists()
    assert json.loads((tmp_path / "HALTED.json").read_text())["task"] == "t0"

    (tmp_path / "HALTED.json").unlink()
    dep.write_bytes(b"v1")
    r = _wrap_checked(floor_python, tmp_path, f"open({str(dep)!r}, 'wb').write(b'v3')")
    assert r.returncode == 75, r.stderr
    outcome = json.loads((tmp_path / "run" / "outcome.json").read_text())
    assert outcome["dependency_changed"][0]["dependency"] == "solver"
    assert json.loads((tmp_path / "HALTED.json").read_text())["when"] == "end"
