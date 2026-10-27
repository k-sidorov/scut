"""Quota accounting: a pending array remainder is one squeue row but many jobs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_toolchain import MINIMAL_CONFIG

from scut import cli
from scut.config import Refusal, ScutError
from scut.model import ResourceLimits, SlurmSpec
from scut.submit import slurm
from scut.submit.slurm import _array_task_count, current_submitted_count


@pytest.mark.parametrize(
    ("job_id", "expected"),
    [
        ("662099", 1),
        ("662100_351", 1),
        ("662100_[352-467%256]", 116),
        ("7_[1,3,5-7]", 5),
        ("8_[0-10:2]", 6),
    ],
)
def test_array_task_count(job_id, expected):
    assert _array_task_count(job_id) == expected


def _fake_squeue(monkeypatch, *, stdout="", returncode=0, stderr="", missing=False):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if missing:
            raise FileNotFoundError(argv[0])
        if returncode and kwargs.get("check"):
            raise subprocess.CalledProcessError(returncode, argv, stdout, stderr)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    monkeypatch.setattr("scut.submit.slurm.subprocess.run", fake_run)
    return calls


def test_submitted_count_expands_pending_array(monkeypatch):
    calls = _fake_squeue(monkeypatch, stdout="662099\n662100_[352-467%256]\n662100_351\n")
    assert current_submitted_count() == 1 + 116 + 1
    assert calls == [["squeue", "--me", "--noheader", "--format=%i"]]


def test_submitted_count_empty_queue(monkeypatch):
    _fake_squeue(monkeypatch, stdout="")
    assert current_submitted_count() == 0


def test_submitted_count_squeue_missing(monkeypatch):
    """No Slurm on this machine: a one-line error, not a traceback."""
    _fake_squeue(monkeypatch, missing=True)
    with pytest.raises(ScutError) as e:
        current_submitted_count()
    assert str(e.value) == "squeue not found; please check your Slurm configuration"


def test_submitted_count_squeue_fails(monkeypatch):
    _fake_squeue(
        monkeypatch,
        returncode=1,
        stderr="slurm_load_jobs error: Unable to contact slurm controller\n",
    )
    with pytest.raises(ScutError) as e:
        current_submitted_count()
    assert str(e.value) == (
        "squeue failed: slurm_load_jobs error: Unable to contact slurm controller"
    )


def test_run_one_is_picklable():
    """submitit ships `run_one` to the compute node; a closure would not survive."""
    import pickle

    assert pickle.loads(pickle.dumps(slurm.run_one)) is slurm.run_one


def test_run_one_returns_on_success_and_raises_on_failure(tmp_path):
    """submitit marks a task FAILED only on an exception: a failed run must raise."""
    ok = [sys.executable, "-c", "pass"]
    assert slurm.run_one(ok, str(tmp_path / "ok")) == 0
    with pytest.raises(slurm.RunFailedError) as e:
        slurm.run_one([sys.executable, "-c", "raise SystemExit(3)"], str(tmp_path / "bad"))
    assert e.value.exit_code == 3


def test_run_failed_survives_pickling():
    """submitit pickles the exception back to the submitting side."""
    import pickle

    back = pickle.loads(pickle.dumps(slurm.RunFailedError(75)))
    assert isinstance(back, slurm.RunFailedError)
    assert back.exit_code == 75
    assert "exited 75" in str(back)


def _built(tmp_path, config: str) -> Path:
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "a.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(config)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def test_slurm_spec_reads_what_was_written(tmp_path):
    tasks = _built(tmp_path, MINIMAL_CONFIG)
    spec, limits = slurm.slurm_spec(json.loads(tasks.read_text()), tasks)
    assert spec == SlurmSpec(experiment_name="t", partition="p", account="a")
    assert limits == ResourceLimits(time_limit_minutes=1, cpus=1, mem_per_cpu=100)


def test_a_missing_slurm_key_is_refused_at_submit_not_at_build(tmp_path, monkeypatch):
    """Build accepts a partial [slurm] (a local-only campaign needs none of it);
    submitting it names every missing key, before asking Slurm for anything."""
    partial = MINIMAL_CONFIG.replace('account = "a"\n', "").replace("cpus = 1\n", "")
    tasks = _built(tmp_path, partial)
    calls = _fake_squeue(monkeypatch)
    monkeypatch.setattr(slurm, "get_submit_quota", lambda: pytest.fail("asked for the quota"))
    with pytest.raises(Refusal) as e:
        slurm.submit(tasks)
    assert "[slurm].account" in e.value.message
    assert "[resource_limits].cpus" in e.value.message
    assert str(tmp_path / "sweep.toml") in e.value.message
    assert calls == []
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"pending"}
