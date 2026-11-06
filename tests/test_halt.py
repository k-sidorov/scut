"""Halting a campaign when a dependency changes under it (`scut.halt`), and resuming it.

The dependency here is a ``file`` one, ``solver.bin``.  The program can rewrite
it during its run (when ``rebuild-once`` exists, which it then removes), which
is the change the check after a run is for.
"""

from __future__ import annotations

import json
import pickle
import shutil
import sys
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from scut import alerts, cli, clock, config, halt, systemd
from scut.config import Refusal, ScutError
from scut.model import HaltPoint
from scut.products import reconcile
from scut.submit import common, local, outcome, slurm
from scut.tasks import task_argv
from scut.wrap import HALT_EXIT, HALT_FILE, OUTCOME_FILE

PROG = """
import os, pathlib, sys
root = pathlib.Path(sys.argv[1])
if (root / "rebuild-once").exists():
    (root / "rebuild-once").unlink()
    (root / "solver.bin").write_bytes(b"rebuilt")
(pathlib.Path(os.environ["EXPERIMENT_RUN_DIR"]) / "out.txt").write_text("x")
"""

CONFIG = f"""
experiment_root = "${{root}}/experiments"

[input.set_a]
arguments = ["std", "path|${{root}}/inputs/*.dzn"]

[program.alpha]
command = ["{sys.executable}", "${{root}}/prog.py", "${{root}}"]
products = ["out.txt"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100

[dependency.solver]
file = "${{root}}/solver.bin"
"""


def campaign(tmp_path: Path, n: int = 3) -> Path:
    (tmp_path / "prog.py").write_text(PROG)
    (tmp_path / "solver.bin").write_bytes(b"v1")
    (tmp_path / "inputs").mkdir()
    for name in "abcdefg"[:n]:
        (tmp_path / "inputs" / f"{name}.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(CONFIG)
    assert cli.main(["build", str(cfg), f"-Droot={tmp_path}"]) == 0
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def rebuild(tmp_path: Path) -> None:
    (tmp_path / "solver.bin").write_bytes(b"v2")


def restore(tmp_path: Path) -> None:
    (tmp_path / "solver.bin").write_bytes(b"v1")


def run_task(tasks: Path, i: int = 0) -> int:
    """What either runner does for one task: start its wrapper, with the checks."""
    data = json.loads(tasks.read_text())
    t = data["tasks"][i]
    return common.start_one(task_argv(t, data, halt.node_checks(data, tasks)), t["run_dir"]).wait()


def run_dir(tasks: Path, i: int = 0) -> Path:
    return Path(json.loads(tasks.read_text())["tasks"][i]["run_dir"])


def outcome_of(tasks: Path, i: int = 0) -> dict:
    return json.loads((run_dir(tasks, i) / OUTCOME_FILE).read_text())


def halt_record(tasks: Path) -> dict:
    return json.loads((tasks.parent / HALT_FILE).read_text())


def statuses(tasks: Path) -> list[str]:
    return [t["status"] for t in json.loads(tasks.read_text())["tasks"]]


def kinds() -> list[str]:
    return sorted(a.kind for a in alerts.load_all())


# --------------------------------------------------------------------------
# the wrapper
# --------------------------------------------------------------------------


def test_a_mismatch_at_start_halts_without_starting_the_program(tmp_path):
    tasks = campaign(tmp_path)
    rebuild(tmp_path)
    assert run_task(tasks) == HALT_EXIT

    record = halt_record(tasks)
    [change] = record["changed"]
    assert change["dependency"] == "solver"
    assert change["path"] == str(tmp_path / "solver.bin")
    assert change["found"] != change["expected"]
    assert record["when"] == "start"
    assert record["task"] == json.loads(tasks.read_text())["tasks"][0]["id"]
    assert record["run_dir"] == str(run_dir(tasks))
    assert record["node"]
    assert not (run_dir(tasks) / "argv.json").exists(), "the program was started"
    assert not (run_dir(tasks) / "out.txt").exists()
    times = {"started_at_us": 0, "finished_at_us": 0}
    assert outcome_of(tasks) | times == {
        "exit_code": None,
        "signal": None,
        **times,
        "products": {},
        "produced": False,
        "halted": True,
    }


def test_a_later_run_of_a_halted_campaign_starts_nothing(tmp_path):
    tasks = campaign(tmp_path)
    rebuild(tmp_path)
    assert run_task(tasks, 0) == HALT_EXIT
    first = halt_record(tasks)
    restore(tmp_path)  # its own check would pass now; the halt still stops it
    assert run_task(tasks, 1) == HALT_EXIT
    assert not (run_dir(tasks, 1) / "argv.json").exists()
    assert outcome_of(tasks, 1)["halted"] is True
    assert halt_record(tasks) == first, "the first run's record must stay"


def test_a_change_during_the_run_is_dependency_changed_and_not_produced(tmp_path):
    tasks = campaign(tmp_path)
    (tmp_path / "rebuild-once").touch()
    assert run_task(tasks) == HALT_EXIT

    out = outcome_of(tasks)
    assert out["exit_code"] == 0, "the program itself succeeded"
    assert out["produced"] is False
    assert out["products"]["out.txt"] is not None
    [change] = out["dependency_changed"]
    assert change["dependency"] == "solver"
    assert halt_record(tasks)["when"] == "end"
    assert halt_record(tasks)["changed"] == out["dependency_changed"]


def test_every_checked_run_records_the_fingerprints_it_ran_with(tmp_path):
    tasks = campaign(tmp_path)
    assert run_task(tasks) == 0
    deps = outcome_of(tasks)["dependencies"]
    recorded = json.loads(tasks.read_text())["dependencies"]["solver"]["file"]
    assert deps["solver"] == recorded
    assert deps["scut-wrapper"]["path"] == json.loads(tasks.read_text())["wrapper_path"]
    assert outcome_of(tasks)["produced"] is True
    assert not (tasks.parent / HALT_FILE).exists()


def test_the_outcome_keeps_the_wrappers_time_apart_from_the_programs(tmp_path):
    tasks = campaign(tmp_path)
    assert run_task(tasks) == 0
    out = outcome_of(tasks)
    times = [
        out["started_at_us"],
        out["program_started_at_us"],
        out["program_exited_at_us"],
        out["finished_at_us"],
    ]
    # Integers, so a JSON reader keeps them exact (a float it may round).
    assert all(type(t) is int for t in times)
    # The checks before and after the program fall in the two outer gaps.
    assert times == sorted(times)
    # Microseconds, not nanoseconds or seconds: within a minute of now.
    assert abs(times[0] - time.time() * 1_000_000) < 60 * 1_000_000
    assert "finished_at" not in out, "float seconds: replaced by finished_at_us"


def test_a_halt_record_reads_as_types_and_keeps_what_it_does_not_know(tmp_path):
    tasks = campaign(tmp_path)
    rebuild(tmp_path)
    assert run_task(tasks) == HALT_EXIT
    written = halt_record(tasks) | {"from_a_newer_wrapper": 1}
    (tasks.parent / HALT_FILE).write_text(json.dumps(written))

    record = halt.read(tasks)
    assert record is not None
    assert record.when is HaltPoint.START
    assert record.run_dir == run_dir(tasks)
    assert record.at.tzinfo is not None
    [change] = record.changed
    assert change.path == tmp_path / "solver.bin"
    assert record.to_json() == written


def test_the_wrapper_halts_when_its_own_file_changed_after_submit(tmp_path):
    tasks = campaign(tmp_path)
    data = json.loads(tasks.read_text())
    wrapper = tmp_path / "installed" / "wrap.py"
    wrapper.parent.mkdir()
    shutil.copy(data["wrapper_path"], wrapper)
    data["wrapper_path"] = str(wrapper)
    t = data["tasks"][0]
    argv = task_argv(t, data, halt.node_checks(data, tasks))  # at submit

    with wrapper.open("a") as fh:  # an upgrade, while the task waits in the queue
        fh.write("# a newer scut\n")
    assert common.start_one(argv, t["run_dir"]).wait() == HALT_EXIT
    [change] = halt_record(tasks)["changed"]
    assert change["dependency"] == "scut-wrapper"
    assert change["path"] == str(wrapper)


def test_the_plan_shows_the_checks_each_run_makes(tmp_path, capsys):
    tasks = campaign(tmp_path)
    assert cli.main(["plan", str(tasks)]) == 0
    argv = capsys.readouterr().out
    assert f"--halt-file {tasks.parent / HALT_FILE}" in argv
    assert f"--expect-file solver {tmp_path / 'solver.bin'} " in argv
    assert "--expect-file scut-wrapper " in argv


@pytest.mark.parametrize("name", ["scut", "scut-wrapper"])
def test_scuts_own_names_cannot_be_declared(name):
    with pytest.raises(ScutError, match="what scut calls its own files"):
        config.dependency_spec(name, {"file": "/x"})


# --------------------------------------------------------------------------
# tasks.json: reconcile, status
# --------------------------------------------------------------------------


def test_reconcile_returns_halted_and_changed_tasks_to_pending(tmp_path):
    tasks = campaign(tmp_path)
    data = json.loads(tasks.read_text())
    outcomes = [
        {"exit_code": None, "signal": None, "produced": False, "halted": True},
        {"exit_code": 0, "signal": None, "produced": False, "dependency_changed": [{}]},
        {"exit_code": 0, "signal": None, "produced": True},
    ]
    for t, out in zip(data["tasks"], outcomes, strict=True):
        t["status"] = "submitted"
        Path(t["run_dir"]).mkdir(parents=True)
        (Path(t["run_dir"]) / OUTCOME_FILE).write_text(json.dumps(out))
    assert reconcile(data)
    assert [t["status"] for t in data["tasks"]] == ["pending", "pending", "done"]
    assert [t.get("dependency_changed") for t in data["tasks"]] == [None, True, None]


def test_status_says_a_campaign_is_halted_and_why(tmp_path, capsys):
    tasks = campaign(tmp_path)
    assert cli.main(["status", str(tasks), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["halted"] is None

    rebuild(tmp_path)
    run_task(tasks)
    assert cli.main(["status", str(tasks), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["halted"] == halt_record(tasks)
    assert cli.main(["status", str(tasks)]) == 0
    text = capsys.readouterr().out
    assert "is halted at" in text
    assert f"solver: {tmp_path / 'solver.bin'} should have sha256" in text
    assert "remedy: restore what the halt names" in text


# --------------------------------------------------------------------------
# the local runner
# --------------------------------------------------------------------------


def test_the_local_runner_stops_at_the_first_halt_and_reports_halted(tmp_path):
    tasks = campaign(tmp_path)
    (tmp_path / "rebuild-once").touch()
    assert local.run_local(tasks, schedule_id="scut-t-h") == common.HALTED

    recorded = json.loads(outcome.path(tasks, "scut-t-h").read_text())
    assert recorded["outcome"] == "halted"
    assert (recorded["ran"], recorded["halted"], recorded["not_started"]) == (1, 1, 2)
    assert recorded["halt"] == halt_record(tasks)
    assert statuses(tasks) == ["pending"] * 3
    assert json.loads(tasks.read_text())["tasks"][0]["dependency_changed"] is True
    assert kinds() == ["campaign.halted", "schedule.halted"]
    [halted] = [a for a in alerts.load_all() if a.kind == "campaign.halted"]
    assert halted.subject == "t#1: halted, solver changed"


def test_a_halted_campaign_is_refused_until_restored_then_resumed(tmp_path):
    tasks = campaign(tmp_path)
    (tmp_path / "rebuild-once").touch()
    assert local.run_local(tasks) == common.HALTED

    with pytest.raises(Refusal) as e:
        local.run_local(tasks)
    assert "is halted at" in e.value.message
    assert "solver.bin had sha256" in e.value.message, "and what the check finds now"
    assert e.value.remedy == halt.REMEDY
    assert statuses(tasks) == ["pending"] * 3

    restore(tmp_path)
    assert local.run_local(tasks) == 0
    assert statuses(tasks) == ["done"] * 3
    assert not (tasks.parent / HALT_FILE).exists()
    [archived] = (tasks.parent / "halts").iterdir()
    assert json.loads(archived.read_text())["when"] == "end"
    data = json.loads(tasks.read_text())
    assert data["tasks"][0]["dependency_changed"] is True, "the evidence survives the rerun"


def test_scheduling_a_halted_campaign_checks_it_but_leaves_the_halt(tmp_path):
    tasks = campaign(tmp_path)
    rebuild(tmp_path)
    run_task(tasks)
    data = json.loads(tasks.read_text())
    with pytest.raises(Refusal, match="is halted at"):
        halt.check(data, tasks, resume=False)
    restore(tmp_path)
    halt.check(data, tasks, resume=False)
    assert (tasks.parent / HALT_FILE).exists(), "only the run itself resumes"


def test_a_halt_by_scut_itself_needs_that_scut_back(tmp_path):
    tasks = campaign(tmp_path)
    found = halt.scut_fingerprint()
    halt.halt_for_scut(tasks, "0" * 64, found, task_id="x", run_dir=str(run_dir(tasks)))
    with pytest.raises(Refusal, match=r"still changed: scut$"):
        halt.check(json.loads(tasks.read_text()), tasks)


def test_resuming_never_overwrites_an_archived_halt(tmp_path):
    tasks = campaign(tmp_path)
    for _ in range(2):
        rebuild(tmp_path)
        run_task(tasks)
        restore(tmp_path)
        halt.check(json.loads(tasks.read_text()), tasks)
    assert len(list((tasks.parent / "halts").iterdir())) == 2


# --------------------------------------------------------------------------
# Slurm: submit, and run_one as submitit runs it on a node
# --------------------------------------------------------------------------


@pytest.fixture
def fake_slurm(monkeypatch):
    """A submitit that records what would be sent to the nodes, and a quota."""
    sent: list[tuple] = []

    class Executor:
        def __init__(self, folder: str) -> None:
            pass

        def update_parameters(self, **kw) -> None:
            pass

        @contextmanager
        def batch(self):
            yield

        def submit(self, fn, *args):
            sent.append((fn, args))
            return SimpleNamespace(job_id=f"9_{len(sent)}")

    monkeypatch.setitem(sys.modules, "submitit", SimpleNamespace(AutoExecutor=Executor))
    monkeypatch.setattr(slurm, "get_submit_quota", lambda *_a, **_k: 100)
    monkeypatch.setattr(slurm, "current_submitted_count", lambda: 0)
    monkeypatch.setattr(slurm, "array_cap", lambda: slurm.CHUNK)
    return sent


def on_nodes(sent: list[tuple]) -> list[int | str]:
    """Run each sent job as a node would; -> its return value, or ``halted``."""
    results: list[int | str] = []
    for fn, args in sent:
        try:
            results.append(fn(*args))
        except slurm.CampaignHaltedError:
            results.append("halted")
    sent.clear()
    return results


def test_a_slurm_campaign_halts_drains_is_refused_and_resumes(tmp_path, fake_slurm):
    tasks = campaign(tmp_path)
    assert slurm.submit(tasks) == 0
    assert statuses(tasks) == ["submitted"] * 3

    rebuild(tmp_path)  # while the jobs wait in the queue
    assert on_nodes(fake_slurm) == ["halted"] * 3
    assert kinds() == ["campaign.halted"], "one alert, from the run that halted it"
    # A halted run reruns later, so it must not count towards the campaign's end.
    assert not (tasks.parent / "finished" / "campaign").exists(), "a halted run took a ticket"

    with pytest.raises(Refusal, match="is halted at"):
        slurm.submit(tasks)
    assert statuses(tasks) == ["pending"] * 3, "reconciled before refusing"
    assert fake_slurm == [], "nothing is added to a halted campaign"

    restore(tmp_path)
    assert slurm.submit(tasks) == 0
    assert len(list((tasks.parent / "halts").iterdir())) == 1
    assert on_nodes(fake_slurm) == [0, 0, 0]
    assert slurm.submit(tasks) == 0
    assert statuses(tasks) == ["done"] * 3


def test_run_one_halts_when_the_node_imports_another_scut(tmp_path, fake_slurm, monkeypatch):
    tasks = campaign(tmp_path, n=1)
    assert slurm.submit(tasks) == 0
    real = halt._sha256
    # As if submit/slurm.py had been rewritten between submit and the job's start.
    monkeypatch.setattr(halt, "_sha256", lambda p: "edited" if p.name == "slurm.py" else real(p))
    assert on_nodes(fake_slurm) == ["halted"]

    [change] = halt_record(tasks)["changed"]
    assert change["dependency"] == "scut"
    assert not (run_dir(tasks) / "argv.json").exists(), "the wrapper was started"
    assert outcome_of(tasks)["halted"] is True
    assert kinds() == ["campaign.halted"]


def test_a_job_queued_by_an_older_scut_still_runs(tmp_path):
    """Its pickle calls run_one(argv, run_dir), with nothing to check."""
    tasks = campaign(tmp_path, n=1)
    data = json.loads(tasks.read_text())
    t = data["tasks"][0]
    assert slurm.run_one(task_argv(t, data), t["run_dir"]) == 0


def test_the_halt_error_survives_the_trip_back_from_the_node():
    """submitit pickles what the job raised, for the submitting side to read."""
    back = pickle.loads(pickle.dumps(slurm.CampaignHaltedError("halted")))
    assert isinstance(back, slurm.CampaignHaltedError)
    assert str(back) == "halted"


def test_scheduling_refuses_a_halted_campaign(tmp_path):
    tasks = campaign(tmp_path)
    rebuild(tmp_path)
    run_task(tasks)
    with pytest.raises(Refusal, match="is halted at"):
        systemd.plan(
            tasks, at=clock.now() + timedelta(hours=1), until=None, jobs=1, grace=None, wake=False
        )
