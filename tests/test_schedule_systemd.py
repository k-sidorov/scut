"""Scheduled local runs against the real systemd user manager.  Opt-in:

    SCUT_SYSTEMD_TESTS=1 uv run pytest -m systemd

These create real timers in ``~/.config/systemd/user`` (named after a unique
throwaway experiment, removed in teardown), so a plain ``pytest`` skips them.
Everything they run is in this repo: the program is
``tests/fixtures/sleeper/sleeper.py``, the sweep beside it.  They pass
``--no-linger-check`` because they run inside a live session.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Set as AbstractSet
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_schedule import assert_terminated_cleanly, build_sleeper, tasks_of

from scut import clock, host, systemd
from scut.submit import common, outcome

pytestmark = [
    pytest.mark.systemd,
    pytest.mark.skipif(
        host.has_slurm(),
        reason="`scut submit --local` in a subprocess, which is refused on a Slurm host",
    ),
    pytest.mark.skipif(
        os.environ.get("SCUT_SYSTEMD_TESTS") != "1",
        reason="creates real systemd user units; set SCUT_SYSTEMD_TESTS=1",
    ),
    pytest.mark.skipif(
        subprocess.run(
            ["systemctl", "--user", "show-environment"], capture_output=True, check=False
        ).returncode
        != 0,
        reason="no reachable systemd user manager",
    ),
]

#: As the session has it, before conftest.py points it at a scratch directory.
REAL_CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME")


@pytest.fixture(autouse=True)
def real_config_home(monkeypatch):
    """The user manager reads units from the real ~/.config, so these tests must
    write them there; conftest.py's scratch config home is undone here."""
    if REAL_CONFIG_HOME is None:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", REAL_CONFIG_HOME)


def scut(*args: str, check_code: int | None = 0) -> dict:
    r = subprocess.run(
        [sys.executable, "-m", "scut.cli", *args], capture_output=True, text=True, check=False
    )
    if check_code is not None:
        assert r.returncode == check_code, f"scut {args} -> {r.returncode}\n{r.stderr}"
    return json.loads(r.stdout) if r.stdout.strip() else {}


@pytest.fixture
def exp():
    """A unique experiment name, and a teardown that leaves no units behind."""
    name = f"itest{uuid.uuid4().hex[:8]}"
    yield name
    for s in systemd.list_schedules():
        if s["id"].startswith(f"scut-{name}-"):
            scut("schedule", "cancel", s["id"], "--stop", "--json", check_code=None)
    left = list(systemd.unit_dir().glob(f"scut-{name}-*"))
    assert not left, f"units left behind: {left}"


def state_of(sid: str) -> dict:
    found = [s for s in scut("schedule", "list", "--json")["schedules"] if s["id"] == sid]
    assert found, f"{sid} vanished from `schedule list`"
    return found[0]


#: The states a schedule ends in; the CLI reports them as plain strings.
TERMINAL = frozenset(s for s in outcome.State if s.is_terminal)


def wait_for(sid: str, states: AbstractSet[str], timeout: float = 60) -> tuple[dict, list[str]]:
    seen: list[str] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = state_of(sid)
        if not seen or seen[-1] != s["state"]:
            seen.append(s["state"])
        if s["state"] in states:
            return s, seen
        time.sleep(0.2)
    pytest.fail(f"{sid} never reached {states}; states seen: {seen}")


def schedule_at(tasks: Path, *extra: str) -> dict:
    return scut("submit", "--local", str(tasks), "--json", "--no-linger-check", *extra)


def test_happy_path(tmp_path, exp):
    tasks = build_sleeper(tmp_path, seconds=1, exp=exp)
    before = clock.now()
    info = schedule_at(tasks, "--at", "+5s", "--jobs", "2")
    lead = datetime.fromisoformat(info["scheduled_for"]) - before
    assert timedelta(seconds=4) <= lead <= timedelta(seconds=6)

    s, seen = wait_for(info["id"], TERMINAL)
    assert seen[0] == "scheduled", seen
    assert "running" in seen, seen
    assert s["state"] == "failed"  # the fixture's one failing cell
    assert s["counts"] == {"done": 3, "failed": 1}
    assert all(t["started_at"] and t["finished_at"] for t in tasks_of(tasks))
    assert Path(info["log"]).exists()
    assert Path(info["outcome_file"]).exists()


def test_deadline_interrupts_and_a_rerun_finishes(tmp_path, exp):
    tasks = build_sleeper(tmp_path, seconds=8, exp=exp)
    info = schedule_at(tasks, "--at", "+3s", "--until", "+3s", "--jobs", "2")
    s, _ = wait_for(info["id"], TERMINAL)
    assert s["state"] == "interrupted"
    ts = tasks_of(tasks)
    assert all(t["status"] == "pending" for t in ts)
    cut = [t for t in ts if t.get("interrupted")]
    assert len(cut) == 2
    assert_terminated_cleanly(cut)  # invariant 4 holds under systemd

    out = scut("submit", "--local", str(tasks), "--json", "--jobs", "4", check_code=1)
    assert (out["ran"], out["done"], out["failed"]) == (4, 3, 1)
    assert not any(t.get("interrupted") for t in tasks_of(tasks))


def test_missed_run_is_skipped(tmp_path, exp):
    """The skip is scut's logic, so run the unit's ExecStart exactly as systemd
    would, with the start already past its not-after."""
    tasks = build_sleeper(tmp_path, exp=exp)
    dry = schedule_at(tasks, "--at", "+1h", "--dry-run")
    argv = list(dry["exec_start"])
    argv[argv.index("--not-after") + 1] = clock.iso(clock.now() - timedelta(minutes=1))
    assert subprocess.run(argv, capture_output=True, check=False).returncode == 0
    out = json.loads(Path(dry["outcome_file"]).read_text())
    assert out["outcome"] == "missed"
    assert not (tmp_path / "markers").exists()
    assert not list(systemd.unit_dir().glob(f"scut-{exp}-*"))  # dry run wrote none


def test_cancel_refuses_a_running_run_unless_stop(tmp_path, exp):
    tasks = build_sleeper(tmp_path, seconds=20, exp=exp)
    info = schedule_at(tasks, "--at", "+3s")
    wait_for(info["id"], {"running"})
    time.sleep(1)  # let the first task get going
    refused = scut("schedule", "cancel", info["id"], "--json", check_code=1)
    assert "--stop" in refused["remedy"]
    assert state_of(info["id"])["state"] == "running"

    out = scut("schedule", "cancel", info["id"], "--stop", "--json")
    assert out["cancelled"][0]["state_before"] == "running"
    ts = tasks_of(tasks)
    assert all(t["status"] == "pending" for t in ts)
    assert sum(bool(t.get("interrupted")) for t in ts) == 1
    assert json.loads(Path(info["outcome_file"]).read_text())["outcome"] == "interrupted"


def test_a_locked_task_set_records_locked(tmp_path, exp):
    tasks = build_sleeper(tmp_path, exp=exp)
    with common.task_lock(tasks) as held:
        assert held
        info = schedule_at(tasks, "--at", "+3s")
        s, _ = wait_for(info["id"], TERMINAL)
    assert s["state"] == "locked"
    status = systemd._show(f"{info['id']}.service", "ExecMainStatus")
    assert status["ExecMainStatus"] == str(common.LOCKED)
    assert not (tmp_path / "markers").exists()
