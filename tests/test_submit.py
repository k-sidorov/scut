"""Quota accounting: a pending array remainder is one squeue row but many jobs."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger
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
    partial = MINIMAL_CONFIG.replace('experiment_name = "t"\n', "").replace("cpus = 1\n", "")
    tasks = _built(tmp_path, partial)
    calls = _fake_squeue(monkeypatch)
    monkeypatch.setattr(
        slurm, "get_submit_quota", lambda *_a, **_k: pytest.fail("asked for the quota")
    )
    with pytest.raises(Refusal) as e:
        slurm.submit(tasks)
    assert "[slurm].experiment_name" in e.value.message
    assert "[resource_limits].cpus" in e.value.message
    assert str(tmp_path / "sweep.toml") in e.value.message
    assert calls == []
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"pending"}


def _recording_submitit(monkeypatch, *, fake_quota: bool = True) -> dict:
    """A submitit that records the executor's parameters and submits nothing;
    with `fake_quota`, also a quota of 100 and an empty queue."""
    params: dict = {}

    class Executor:
        def __init__(self, folder: str) -> None:
            pass

        def update_parameters(self, **kw) -> None:
            params.update(kw)

        @contextmanager
        def batch(self):
            params.setdefault("batches", []).append(0)
            yield

        def submit(self, fn, *args):
            if "batches" in params:
                params["batches"][-1] += 1
            return SimpleNamespace(job_id="9_0")

    monkeypatch.setitem(sys.modules, "submitit", SimpleNamespace(AutoExecutor=Executor))
    if fake_quota:
        monkeypatch.setattr(slurm, "get_submit_quota", lambda *_a, **_k: 100)
        monkeypatch.setattr(slurm, "current_submitted_count", lambda: 0)
        monkeypatch.setattr(slurm, "array_cap", lambda: slurm.CHUNK)
    return params


def test_constraint_and_qos_reach_sbatch(tmp_path, monkeypatch):
    """A partition with Intel and AMD nodes (M3 has both) needs a CPU type pinned,
    and a site with many QOS may need one named."""
    config = MINIMAL_CONFIG.replace(
        'account = "a"\n', 'account = "a"\nconstraint = "amd"\nqos = "normal"\n'
    )
    tasks = _built(tmp_path, config)
    spec, _ = slurm.slurm_spec(json.loads(tasks.read_text()), tasks)
    assert (spec.constraint, spec.qos) == ("amd", "normal")

    params = _recording_submitit(monkeypatch)
    assert slurm.submit(tasks) == 0
    assert params["slurm_constraint"] == "amd"
    assert params["slurm_qos"] == "normal"


def test_without_constraint_or_qos_sbatch_gets_neither(tmp_path, monkeypatch):
    """Campaigns that never set them submit exactly as before."""
    tasks = _built(tmp_path, MINIMAL_CONFIG)
    params = _recording_submitit(monkeypatch)
    assert slurm.submit(tasks) == 0
    assert "slurm_constraint" not in params
    assert "slurm_qos" not in params


def test_a_constraint_that_is_not_a_string_is_refused(tmp_path):
    config = MINIMAL_CONFIG.replace('account = "a"\n', 'account = "a"\nconstraint = ["amd"]\n')
    tasks = _built(tmp_path, config)
    with pytest.raises(Refusal, match=r"\[slurm\]\.constraint"):
        slurm.slurm_spec(json.loads(tasks.read_text()), tasks)


QOS_FIXTURES = Path(__file__).parent / "fixtures" / "qos"


def _fake_slurm_queries(monkeypatch, cluster: str) -> list:
    """sacctmgr, scontrol and squeue answering from tests/fixtures/qos/<cluster>.*;
    a missing file is a query that printed nothing."""
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "squeue":  # nothing of ours queued yet
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "scontrol":
            kind = argv[2]  # scontrol show <partition|config>
        elif "withassoc" in argv:
            kind = "limits"
        else:
            kind = argv[2]  # sacctmgr show <qos|assoc>
        path = QOS_FIXTURES / f"{cluster}.{kind}"
        return subprocess.CompletedProcess(argv, 0, path.read_text() if path.exists() else "", "")

    monkeypatch.setattr("scut.submit.slurm.subprocess.run", fake_run)
    return calls


def test_delftblue_quota_is_the_job_qos_limit(monkeypatch):
    """Real DelftBlue output: QOS normal's 10000 applies, not the research
    account's MaxSubmit of 1000 (Slurm's hierarchy; campaigns of over 10000
    tasks have been submitted there).  One call per query."""
    calls = _fake_slurm_queries(monkeypatch, "delftblue")
    assert slurm.get_submit_quota(SlurmSpec("t", "compute-p2", "research-eemcs-st"), 40) == 10000
    assert len(calls) == 4
    assert ["scontrol", "show", "partition", "compute-p2"] in calls


def test_the_innovation_account_is_warned_about_at_submit(monkeypatch):
    _fake_slurm_queries(monkeypatch, "delftblue")
    messages: list[str] = []
    sink = logger.add(messages.append, format="{message}")
    try:
        slurm.get_submit_quota(SlurmSpec("t", "compute-p2", "innovation"), 40)
    finally:
        logger.remove(sink)
    assert any("runs 1 task at a time" in m for m in messages), messages


def test_submit_stops_at_the_limit(tmp_path, monkeypatch):
    """A quota of 10: of 15 tasks, 10 go in one batch and submit returns
    cleanly, rather than trying the next and failing in sbatch."""
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    for i in range(15):
        (inputs / f"i{i:02d}.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(MINIMAL_CONFIG.replace('account = "a"', 'account = "nq46"'))
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
    tasks = (tmp_path / "experiments" / "latest" / "tasks.json").resolve()

    params = _recording_submitit(monkeypatch, fake_quota=False)
    _fake_slurm_queries(monkeypatch, "tiny")  # and squeue: the quota is read for real
    assert slurm.submit(tasks) == 0
    statuses = [t["status"] for t in json.loads(tasks.read_text())["tasks"]]
    assert (statuses.count("submitted"), statuses.count("pending")) == (10, 5)
    assert params["slurm_account"] == "nq46"


def _campaign_of(tmp_path, n: int, config: str = MINIMAL_CONFIG) -> Path:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    for i in range(n):
        (inputs / f"i{i:02d}.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(config)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def test_arrays_are_capped_at_max_array_size(tmp_path, monkeypatch):
    """A cluster whose MaxArraySize is below scut's 1000 gets smaller arrays,
    rather than an sbatch that Slurm rejects."""
    tasks = _campaign_of(tmp_path, 10, MINIMAL_CONFIG.replace('account = "a"', 'account = "nq46"'))
    params = _recording_submitit(monkeypatch, fake_quota=False)
    _fake_slurm_queries(monkeypatch, "tiny")  # tiny.config: MaxArraySize = 4
    assert slurm.submit(tasks) == 0
    assert params["batches"] == [4, 4, 2]


def test_max_array_size_unknown_keeps_chunk(monkeypatch):
    _fake_slurm_queries(monkeypatch, "delftblue")  # no .config: scontrol prints nothing
    assert slurm.array_cap() == slurm.CHUNK


def test_account_is_optional_and_the_default_accounts_limits_apply(tmp_path, monkeypatch):
    """No [slurm] account: sbatch gets none, Slurm charges the default account,
    and scut reads that account's limits (DelftBlue: innovation, 1 at a time)."""
    tasks = _campaign_of(tmp_path, 3, MINIMAL_CONFIG.replace('account = "a"\n', ""))
    params = _recording_submitit(monkeypatch, fake_quota=False)
    _fake_slurm_queries(monkeypatch, "delftblue")
    messages: list[str] = []
    sink = logger.add(messages.append, format="{message}")
    try:
        assert slurm.submit(tasks) == 0
    finally:
        logger.remove(sink)
    assert "slurm_account" not in params
    assert any("account innovation runs 1 task at a time" in m for m in messages), messages
