"""Quota accounting: a pending array remainder is one squeue row but many jobs."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from loguru import logger
from test_toolchain import MINIMAL_CONFIG, NO_SUMMARY

from scut import alerts, cli, halt, host, limits, wrap
from scut.config import Refusal, ScutError
from scut.model import ResourceLimits, SlurmSpec
from scut.submit import slurm
from scut.submit.slurm import _array_task_count, current_submitted_count
from scut.tasks import task_argv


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


def test_run_one_goes_on_through_the_time_limit_warning(tmp_path, monkeypatch):
    """SIGUSR2 ahead of the limit does not end the job (#59).

    submitit's handler for it raises in `run_one`'s wait when the job cannot
    be checkpointed, which ended the job, and the run, minutes early.  The
    stand-in below raises the same way; the program sends the signal to its
    parent, the process `run_one` runs in.
    """

    def submitit_handler(signum, frame):
        raise RuntimeError("Job not requeued because: timed-out and not checkpointable.")

    previous = signal.signal(signal.SIGUSR2, submitit_handler)
    try:
        prog = "import os, signal, time; os.kill(os.getppid(), signal.SIGUSR2); time.sleep(0.2)"
        assert slurm.run_one([sys.executable, "-c", prog], str(tmp_path / "run")) == 0
    finally:
        signal.signal(signal.SIGUSR2, previous)


def test_run_one_starts_the_run_with_sigusr2_at_its_default(tmp_path):
    """`run_one` replaces submitit's handler with one that does nothing, not
    with SIG_IGN, which the wrapper and the program would inherit: a shell
    script cannot even trap a signal it started with ignored."""
    prog = "import signal, sys; sys.exit(signal.getsignal(signal.SIGUSR2) is not signal.SIG_DFL)"
    previous = signal.getsignal(signal.SIGUSR2)
    try:
        assert slurm.run_one([sys.executable, "-c", prog], str(tmp_path / "run")) == 0
    finally:
        signal.signal(signal.SIGUSR2, previous)


def test_the_batch_shell_alone_gets_sigusr2_and_ignores_it(tmp_path, fake_submitit):
    """submitit's ``--signal=USR2@90`` went to the job step, where it ended
    runs minutes early or killed them outright (#59).  The batch script scut
    submits sends it to the batch shell, which ignores it before ``srun``."""
    from submitit.slurm.slurm import _make_sbatch_string

    assert slurm.submit(_sleeper(tmp_path)) == 0
    [array] = fake_submitit
    script = _make_sbatch_string(
        command="python3 -m submitit.core._submit",
        folder=tmp_path / "slurmlogs",
        setup=array["slurm_setup"],
        additional_parameters=array["slurm_additional_parameters"],
    )
    lines = script.splitlines()
    assert [line for line in lines if line.startswith("#SBATCH --signal")] == [
        "#SBATCH --signal=B:USR2@90"
    ]
    srun = next(i for i, line in enumerate(lines) if line.startswith("srun "))
    assert lines.index("trap '' USR2") < srun


#: A program that stands for scut's wrapper and what it starts: a child in its
#: process group that waits for SIGTERM, and a parent that, once the child is
#: ready, sends SIGTERM to `run_one`'s process, as Slurm does at the time limit.
#: The parent survives SIGTERM, as the wrapper does.  Exits 0 only if the
#: child got SIGTERM, 1 if it waited 10 s in vain.
TERM_AT_THE_LIMIT = """
import os, signal, subprocess, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c", '''
import signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
print("ready", flush=True)
time.sleep(10)
sys.exit(1)
'''], stdout=subprocess.PIPE)
child.stdout.readline()
os.kill(os.getppid(), signal.SIGTERM)
sys.exit(child.wait())
"""


def test_run_one_passes_sigterm_on_to_the_whole_run(tmp_path):
    """At the time limit, Slurm sends SIGTERM only to the process srun started,
    which is `run_one`'s; `run_one` passes it on to the wrapper's process group.

    On DelftBlue (2026-11-10) no other process of the step got it, and
    submitit's own handler for SIGTERM only logs it, so the wrapper was never
    told: it and the program were killed by SIGKILL once ``KillWait`` was up,
    with no ``outcome.json``.  The stand-in below logs nothing either.
    """

    def submitit_bypass(signum, frame):
        pass

    previous = signal.signal(signal.SIGTERM, submitit_bypass)
    try:
        argv = [sys.executable, "-c", TERM_AT_THE_LIMIT]
        assert slurm.run_one(argv, str(tmp_path / "run")) == 0
        assert signal.getsignal(signal.SIGTERM) is submitit_bypass
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_run_one_passes_on_a_sigterm_that_came_before_the_wrapper(tmp_path, monkeypatch):
    """A SIGTERM between `run_one`'s start and the wrapper's is not lost: the
    wrapper gets it as soon as it exists (here a program that dies of it)."""
    from scut.submit.common import start_one

    def start_after_sigterm(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        return start_one(*args, **kwargs)

    monkeypatch.setattr("scut.submit.slurm.start_one", start_after_sigterm)
    previous = signal.signal(signal.SIGTERM, lambda *_: None)  # submitit's bypass
    try:
        argv = [sys.executable, "-c", "import time; time.sleep(10)"]
        with pytest.raises(slurm.RunFailedError) as e:
            slurm.run_one(argv, str(tmp_path / "run"))
        assert e.value.exit_code == -signal.SIGTERM
    finally:
        signal.signal(signal.SIGTERM, previous)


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
    cfg.write_text(config + NO_SUMMARY)  # these tests are about the arrays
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


#: MINIMAL_CONFIG as someone writes it for a local run: no Slurm tables at all.
LOCAL_ONLY_CONFIG = MINIMAL_CONFIG.split("[slurm]")[0]


def test_a_local_campaign_needs_neither_slurm_table(tmp_path):
    """Both tables are written to tasks.json even when empty, so that readers
    (and older scut versions) can index them as they always have."""
    tasks = _built(tmp_path, LOCAL_ONLY_CONFIG)
    data = json.loads(tasks.read_text())
    assert data["slurm"] == {}
    assert data["resource_limits"] == {}


def test_a_campaign_without_the_tables_is_refused_at_submit(tmp_path, monkeypatch):
    """One built on a laptop and carried to a cluster: the refusal names all
    the keys, and nothing is asked of Slurm."""
    tasks = _built(tmp_path, LOCAL_ONLY_CONFIG)
    calls = _fake_squeue(monkeypatch)
    with pytest.raises(Refusal) as e:
        slurm.submit(tasks)
    assert "[slurm].experiment_name" in e.value.message
    assert "[slurm].partition" in e.value.message
    assert "[resource_limits].time_limit_minutes" in e.value.message
    assert calls == []


def test_a_slurm_host_refuses_to_build_without_the_tables(tmp_path, monkeypatch, capsys):
    """There the campaign can only be submitted, so the refusal comes at build,
    before any numbered dir exists."""
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "a.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(LOCAL_ONLY_CONFIG)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}", "--json"]) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert "[slurm].partition" in error
    assert "[resource_limits].cpus" in error
    assert not (tmp_path / "experiments").exists()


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
        monkeypatch.setattr(slurm, "cluster_config", lambda: "")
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
    # No summary job: its kept slot would make it 9 of 15.
    cfg.write_text(MINIMAL_CONFIG.replace('account = "a"', 'account = "nq46"') + NO_SUMMARY)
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
    cfg.write_text(config + NO_SUMMARY)  # these tests are about the arrays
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


def test_delftblue_gets_scuts_default_array_size(monkeypatch):
    """MaxArraySize 1001 and no max_array_tasks (scontrol, 2026-11-07): the
    cluster allows 1001 tasks, and scut's default of 1000 stands."""
    _fake_slurm_queries(monkeypatch, "delftblue")
    spec = SlurmSpec(experiment_name="x", partition="compute-p2")
    assert slurm.array_cap(spec) == limits.ArraySize(slurm.CHUNK, "scut's default")


@pytest.mark.parametrize(
    ("configured", "config", "expected"),
    [
        (None, "", (1000, "scut's default")),
        (2500, "", (2500, "[slurm] array_size")),
        (250, "MaxArraySize = 1001", (250, "[slurm] array_size")),
        (
            2500,
            "MaxArraySize = 1001",
            (1001, "the cluster's MaxArraySize 1001, below [slurm] array_size"),
        ),
        (
            None,
            "MaxArraySize = 5001\nSchedulerParameters = bf_interval=60,max_array_tasks=400,defer",
            (400, "the cluster's max_array_tasks 400, below scut's default"),
        ),
        (None, "SchedulerParameters = bf_interval=60,bf_max_job_user=50", (1000, "scut's default")),
    ],
)
def test_array_size_is_the_config_or_default_cut_to_the_clusters_limits(
    configured, config, expected
):
    """A larger array_size is allowed; above a cluster limit, it is cut, never refused."""
    size = limits.array_size(configured, 1000, config)
    assert (size.value, size.set_by) == expected


def test_array_size_from_the_config_reaches_the_batches(tmp_path, monkeypatch):
    config = MINIMAL_CONFIG.replace('account = "a"', 'account = "a"\narray_size = 3')
    tasks = _campaign_of(tmp_path, 7, config)
    params = _recording_submitit(monkeypatch)
    assert slurm.submit(tasks) == 0
    assert params["batches"] == [3, 3, 1]


@pytest.mark.parametrize("value", ['"2000"', "0", "-5", "true", "2.5"])
def test_an_array_size_that_is_not_a_positive_count_is_refused(tmp_path, value):
    config = MINIMAL_CONFIG.replace('account = "a"', f'account = "a"\narray_size = {value}')
    tasks = _campaign_of(tmp_path, 1, config)
    data = json.loads(tasks.read_text())
    with pytest.raises(Refusal, match="array_size must be a positive whole number"):
        slurm.slurm_spec(data, tasks)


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


# --------------------------------------------------------------------------
# what reaches submitit: mail, and array names (nothing is submitted)
# --------------------------------------------------------------------------


class FakeExecutor:
    """Stands in for submitit.AutoExecutor: records parameters per array."""

    arrays: ClassVar[list[dict]] = []

    def __init__(self, folder: str) -> None:
        self.params: dict = {}
        self.next_id = 100

    def update_parameters(self, **kw) -> None:
        self.params.update(kw)

    @contextlib.contextmanager
    def batch(self):
        jobs: list = []
        self._jobs = jobs
        yield
        FakeExecutor.arrays.append({**self.params, "size": len(jobs)})
        for i, job in enumerate(jobs):
            job.job_id = f"{self.next_id}_{i}"
        self.next_id += 1

    def submit(self, fn, *args):
        job = types.SimpleNamespace(job_id=None, fn=fn, args=args)
        self._jobs.append(job)
        return job


@pytest.fixture
def fake_submitit(monkeypatch):
    import submitit

    FakeExecutor.arrays = []
    monkeypatch.setattr(submitit, "AutoExecutor", FakeExecutor)
    monkeypatch.setattr(slurm, "get_submit_quota", lambda *_a, **_k: 5000)
    monkeypatch.setattr(slurm, "current_submitted_count", lambda: 0)
    monkeypatch.setattr(slurm, "cluster_config", lambda: "")  # no limits: CHUNK applies
    return FakeExecutor.arrays


def _sleeper(tmp_path) -> Path:
    from test_schedule import build_sleeper

    return build_sleeper(tmp_path, exp="lift", summary=False)  # about the arrays


def _alerts_toml(text: str) -> None:
    from scut.alerts import settings

    settings.config_path().parent.mkdir(parents=True, exist_ok=True)
    settings.config_path().write_text(text)


def test_arrays_are_named_after_the_campaign_and_their_range(tmp_path, monkeypatch, fake_submitit):
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)
    assert slurm.submit(tasks) == 0
    version = tasks.parent.name
    assert [(a["name"], a["size"]) for a in fake_submitit] == [
        (f"lift-v{version}:1-2/4", 2),
        (f"lift-v{version}:3-4/4", 2),
    ]
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"submitted"}


def test_no_slurm_table_means_no_mail(tmp_path, fake_submitit):
    _alerts_toml('[mail]\nto = "me@example.org"\n')
    assert slurm.submit(_sleeper(tmp_path)) == 0
    [array] = fake_submitit
    assert "mail-type" not in array["slurm_additional_parameters"]
    assert array["slurm_additional_parameters"]["ntasks"] == 1


@pytest.mark.parametrize(("mode", "mail_type"), [("failures", "FAIL"), ("all", "END,FAIL")])
def test_slurm_mail_sets_the_mail_type_and_no_mail_user(tmp_path, fake_submitit, mode, mail_type):
    _alerts_toml(f'[slurm]\nmail = "{mode}"\n')
    assert slurm.submit(_sleeper(tmp_path)) == 0
    [array] = fake_submitit
    extra = array["slurm_additional_parameters"]
    assert extra["mail-type"] == mail_type
    assert "mail-user" not in extra


def test_a_muted_campaign_is_submitted_without_mail(tmp_path, fake_submitit):
    _alerts_toml('[slurm]\nmail = "all"\n')
    tasks = _sleeper(tmp_path)
    alerts.mute(tasks)
    assert slurm.submit(tasks) == 0
    [array] = fake_submitit
    assert "mail-type" not in array["slurm_additional_parameters"]


@pytest.mark.parametrize(
    ("text", "complaint"),
    [
        ('[slurm]\nmail = "sometimes"\n', 'mail must be "failures" or "all"'),
        ('[slurm]\nmail = "all"\nmail_user = "me@x"\n', "unknown key(s) mail_user"),
    ],
)
def test_a_bad_slurm_table_stops_the_submission(tmp_path, fake_submitit, text, complaint):
    _alerts_toml(text)
    tasks = _sleeper(tmp_path)
    with pytest.raises(ScutError, match=re.escape(complaint)):
        slurm.submit(tasks)
    assert fake_submitit == []


# --------------------------------------------------------------------------
# Stopped between sbatch and tasks.json: the batch must not be submitted twice
# --------------------------------------------------------------------------


class Interrupted(Exception):  # noqa: N818 -- names the event, as the test reads it
    pass


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_a_signal_during_sbatch_waits_until_the_batch_is_recorded(
    tmp_path, monkeypatch, fake_submitit, signum
):
    """Ctrl-C, a dropped ssh session or a kill, arriving just as sbatch has
    accepted an array: the array is queued, so tasks.json must say so before
    scut stops, or the next submit queues the same tasks again."""
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)

    def stop(*_a):
        raise Interrupted

    previous = signal.signal(signum, stop)
    original_batch = FakeExecutor.batch

    @contextlib.contextmanager
    def batch_then_signal(self):
        with original_batch(self):
            yield
        os.kill(os.getpid(), signum)  # sbatch has returned: the array is queued

    monkeypatch.setattr(FakeExecutor, "batch", batch_then_signal)
    try:
        with pytest.raises(Interrupted):
            slurm.submit(tasks)
    finally:
        signal.signal(signum, previous)

    assert len(fake_submitit) == 1, "stopped after the first array"
    statuses = [(t["status"], t["slurm_job_id"]) for t in json.loads(tasks.read_text())["tasks"]]
    assert statuses == [
        ("submitted", "100_0"),
        ("submitted", "100_1"),
        ("pending", None),
        ("pending", None),
    ]
    assert signal.pthread_sigmask(signal.SIG_BLOCK, []) == set(), "signals unblocked again"


def test_a_failed_write_after_sbatch_is_kept_and_settled_by_the_next_submit(
    tmp_path, monkeypatch, fake_submitit
):
    """tasks.json cannot be written (home over quota, an NFS error) after sbatch
    accepted the array: its job ids go into a small file of their own, and the
    next submit records them instead of submitting those tasks again."""
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)
    from scut.submit.common import persist as real_persist

    def full_disk(*_a):
        raise OSError(122, "Disk quota exceeded")

    monkeypatch.setattr(slurm, "persist", full_disk)
    with pytest.raises(ScutError, match=r"job 100.*next `scut submit` records them"):
        slurm.submit(tasks)
    assert len(fake_submitit) == 1
    assert {t["status"] for t in json.loads(tasks.read_text())["tasks"]} == {"pending"}
    (kept,) = (tasks.parent / "unrecorded").iterdir()

    monkeypatch.setattr(slurm, "persist", real_persist)
    assert slurm.submit(tasks) == 0
    recorded = [(t["status"], t["slurm_job_id"]) for t in json.loads(tasks.read_text())["tasks"]]
    assert recorded[:2] == [("submitted", "100_0"), ("submitted", "100_1")]
    assert [a["size"] for a in fake_submitit] == [2, 2], "only the other two were submitted"
    assert not kept.exists()


def test_when_nothing_can_be_written_the_error_names_the_jobs(tmp_path, monkeypatch, fake_submitit):
    tasks = _sleeper(tmp_path)
    monkeypatch.setattr(slurm, "CHUNK", 2)

    def full_disk(*_a, **_k):
        raise OSError(122, "Disk quota exceeded")

    monkeypatch.setattr(slurm, "persist", full_disk)
    monkeypatch.setattr(slurm, "write_json", full_disk)
    with pytest.raises(ScutError, match=r"scancel 100") as e:
        slurm.submit(tasks)
    assert "100_0" in str(e.value)


def test_plan_shows_how_the_pending_tasks_would_be_cut_into_arrays(tmp_path, capsys):
    config = MINIMAL_CONFIG.replace('account = "a"', 'account = "a"\narray_size = 3')
    tasks = _campaign_of(tmp_path, 7, config)
    capsys.readouterr()
    assert cli.main(["plan", str(tasks)]) == 0
    out = capsys.readouterr().out
    assert "up to 3 tasks ([slurm] array_size)" in out
    assert "7 pending tasks make 3 array(s)" in out


# --------------------------------------------------------------------------
# GPUs: what reaches submitit
# --------------------------------------------------------------------------


def _with_limits(tasks: Path, **limits) -> Path:
    data = json.loads(tasks.read_text())
    data["resource_limits"].update(limits)
    tasks.write_text(json.dumps(data))
    return tasks


def test_gpus_reach_sbatch_as_gpus_per_task(tmp_path, fake_submitit):
    assert slurm.submit(_with_limits(_sleeper(tmp_path), gpus=1)) == 0
    [array] = fake_submitit
    assert array["slurm_gpus_per_task"] == 1
    # DelftBlue rejects the other two spellings.
    assert not {"slurm_gres", "gpus_per_node"} & set(array)


def test_without_gpus_nothing_about_them_reaches_sbatch(tmp_path, fake_submitit):
    assert slurm.submit(_sleeper(tmp_path)) == 0
    [array] = fake_submitit
    assert not [key for key in array if "gpu" in key or "gres" in key]


def test_submitit_writes_the_gpu_directive():
    """submitit must know the parameter by the name scut gives it."""
    from submitit.slurm.slurm import _make_sbatch_string

    script = _make_sbatch_string("true", folder="logs", gpus_per_task=1)
    assert "#SBATCH --gpus-per-task=1" in script


@pytest.mark.parametrize("bad", ["1", True, -1])
def test_gpus_that_are_not_a_number_are_refused_at_submit(tmp_path, fake_submitit, bad):
    with pytest.raises(Refusal, match=r"\[resource_limits\]\.gpus must be"):
        slurm.submit(_with_limits(_sleeper(tmp_path), gpus=bad))
    assert not fake_submitit


def test_local_gpu_tasks_do_not_run_side_by_side(tmp_path):
    from scut.submit.local import run_local

    tasks = _with_limits(_sleeper(tmp_path), gpus=1)
    with pytest.raises(Refusal, match="would run them on the same one"):
        run_local(tasks, jobs=2)
    assert run_local(tasks, jobs=1) == 1  # it ran; the fixture fails one arm


def test_a_misspelt_limit_is_warned_about_at_build():
    from scut.config import validate

    cfg = {
        "experiment_root": "x",
        "input": {"a": {"arguments": ["config", "path|*.toml"]}},
        "program": {"p": {"command": ["true"]}},
        "resource_limits": {"gpu": 1},
    }
    said: list[str] = []
    sink = logger.add(said.append, level="WARNING")
    try:
        validate(cfg, "sweep.toml")
    finally:
        logger.remove(sink)
    assert "scut does not read, gpu" in "".join(said)
    with pytest.raises(ScutError, match="gpus must be a positive"):
        validate({**cfg, "resource_limits": {"gpus": 0}}, "sweep.toml")


def _with_slurm(tasks: Path, **slurm_keys) -> Path:
    data = json.loads(tasks.read_text())
    data["slurm"].update(slurm_keys)
    tasks.write_text(json.dumps(data))
    return tasks


def _queued(monkeypatch, *ids: str) -> None:
    monkeypatch.setattr(slurm, "queued_array_ids", lambda: set(ids))


def test_a_cpu_campaign_has_no_cap_and_no_chain(tmp_path, monkeypatch, fake_submitit):
    monkeypatch.setattr(slurm, "CHUNK", 2)
    assert slurm.submit(_sleeper(tmp_path)) == 0
    for array in fake_submitit:
        assert "slurm_array_parallelism" not in array
        assert "slurm_dependency" not in array


@pytest.mark.parametrize(("keys", "cap"), [({}, 8), ({"max_running": 3}, 3)])
def test_gpu_arrays_are_capped_and_each_waits_for_the_one_before(
    tmp_path, monkeypatch, fake_submitit, keys, cap
):
    """`%N` is per array: without the chain, two arrays would run 2N tasks."""
    monkeypatch.setattr(slurm, "CHUNK", 2)
    tasks = _with_slurm(_with_limits(_sleeper(tmp_path), gpus=1), **keys)
    assert slurm.submit(tasks) == 0
    assert [a["slurm_array_parallelism"] for a in fake_submitit] == [cap, cap]
    first, second = fake_submitit
    assert "slurm_dependency" not in first
    assert second["slurm_dependency"] == "afterany:100"


def test_the_chain_reaches_across_submits(tmp_path, monkeypatch, fake_submitit):
    monkeypatch.setattr(slurm, "CHUNK", 2)
    tasks = _with_slurm(_sleeper(tmp_path), max_running=1)
    assert slurm.submit(tasks, limit=2) == 0
    _queued(monkeypatch, "100")
    assert slurm.submit(tasks) == 0
    assert fake_submitit[1]["slurm_dependency"] == "afterany:100"


def test_a_cap_that_is_not_a_number_is_refused(tmp_path, fake_submitit):
    with pytest.raises(Refusal, match=r"\[slurm\]\.max_running must be"):
        slurm.submit(_with_slurm(_sleeper(tmp_path), max_running="4"))
    assert not fake_submitit


def test_submitit_writes_the_cap_and_the_dependency():
    from submitit.slurm.slurm import _make_sbatch_string

    script = _make_sbatch_string(
        "true", folder="logs", map_count=20, array_parallelism=8, dependency="afterany:5"
    )
    assert "#SBATCH --array=0-19%8" in script
    assert "#SBATCH --dependency=afterany:5" in script


# --------------------------------------------------------------------------
# a wrapper that never starts
# --------------------------------------------------------------------------


def _ref(tasks: Path):
    return {"tasks_path": str(tasks), "task_id": "t", "position": 1, "total": 4}


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["/bin/sh", "-c", "kill -ILL $$"], -signal.SIGILL),
        (["/no/such/python"], 127),
    ],
)
def test_a_wrapper_that_never_starts_leaves_an_outcome_and_one_alert(tmp_path, argv, code):
    tasks = _sleeper(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    # An earlier submission's record must not vouch for this one.
    (run_dir / "outcome.json").write_text('{"halted": true}')
    for _ in range(2):
        with pytest.raises(slurm.RunFailedError):
            slurm.run_one(argv, str(run_dir), _ref(tasks))
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert (outcome["exit_code"], outcome["wrapper_never_started"]) == (code, argv[0])
    [alert] = [a for a in alerts.load_all() if a.kind == "wrapper.unstarted"]
    assert "never started" in alert.subject


@pytest.mark.parametrize(
    "script",
    [
        "exit 0",
        "kill -TERM $$",  # cancelled, or at the time limit
        'echo "[]" > "$EXPERIMENT_RUN_DIR/argv.json"; exit 3',  # it got to the program
    ],
)
def test_other_ends_are_not_taken_for_a_wrapper_that_never_started(tmp_path, script):
    run_dir = tmp_path / "run"
    with contextlib.suppress(slurm.RunFailedError):
        slurm.run_one(["/bin/sh", "-c", script], str(run_dir))
    assert not (run_dir / "outcome.json").exists()


# --------------------------------------------------------------------------
# which GPU a run got
# --------------------------------------------------------------------------


def _fake_nvidia_smi(tmp_path, monkeypatch, script: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "nvidia-smi").write_text(f"#!/bin/sh\n{script}\n")
    (bin_dir / "nvidia-smi").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


def test_a_gpu_run_records_its_card(tmp_path, monkeypatch):
    _fake_nvidia_smi(tmp_path, monkeypatch, 'echo "NVIDIA A100 80GB PCIe, GPU-c63f"')
    run_dir = tmp_path / "run"
    args = ["run", "--record-gpus", "--run-dir", str(run_dir), "--", "true"]
    assert wrap.main(args) == 0
    outcome = json.loads((run_dir / "outcome.json").read_text())
    assert outcome["gpus"] == [{"name": "NVIDIA A100 80GB PCIe", "uuid": "GPU-c63f"}]


def test_a_gpu_that_cannot_be_named_does_not_stop_the_run(tmp_path, monkeypatch, capsys):
    _fake_nvidia_smi(tmp_path, monkeypatch, "echo broken >&2; exit 9")
    monkeypatch.setattr(wrap, "READ_PAUSE_S", 0)
    run_dir = tmp_path / "run"
    assert wrap.main(["run", "--record-gpus", "--run-dir", str(run_dir), "--", "true"]) == 0
    assert "gpus" not in json.loads((run_dir / "outcome.json").read_text())
    assert "not recording the GPU: exit 9: broken" in capsys.readouterr().err


def test_only_gpu_campaigns_ask_the_wrapper_for_the_card(tmp_path):
    tasks = _sleeper(tmp_path)
    data = json.loads(tasks.read_text())
    task = data["tasks"][0]
    plain = task_argv(task, data, halt.node_checks(data, tasks))
    data["resource_limits"]["gpus"] = 1
    asked = task_argv(task, data, halt.node_checks(data, tasks))
    assert "--record-gpus" not in plain
    assert asked.index("--record-gpus") < asked.index("--")
