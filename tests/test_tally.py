"""The end of a run, reported from the node: tickets, array.finished, campaign.finished.

Nothing is submitted.  ``run_one`` is called here as submitit would call it on
a node, with the Slurm array's environment variables set by hand, and runs the
real wrapper on the sleeper fixture (2 inputs x 2 arms; ``b``/arm ``y`` fails).
"""

from __future__ import annotations

import json
import multiprocessing
import re
import socket
import subprocess
from pathlib import Path

import pytest
from loguru import logger
from test_schedule import build_sleeper

from scut import alerts, tally
from scut.alerts import ArrayFinished, Severity, settings
from scut.config import ScutError
from scut.model import TaskRef, TasksFile
from scut.submit import slurm
from scut.tasks import task_argv


def _run(position: int, exit_code: int = 0, host: str = "cmp100") -> tally.FinishedRun:
    return tally.FinishedRun(position, exit_code, host, f"/runs/{position}")


def _take_in_child(directory: str, barrier, i: int) -> int:  # pragma: no cover -- a child
    barrier.wait()
    return tally.take_ticket(Path(directory), _run(i))


def test_concurrent_takers_get_every_number_once(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    n = 6
    with ctx.Manager() as manager:
        barrier = manager.Barrier(n)
        with ctx.Pool(n) as pool:
            numbers = pool.starmap(_take_in_child, [(str(tmp_path), barrier, i) for i in range(n)])
    assert sorted(numbers) == list(range(1, n + 1))
    runs = tally.read_tickets(tmp_path, n)
    assert sorted(r.position for r in runs if r) == list(range(n))


def test_a_stale_hint_still_finds_the_next_free_number(tmp_path, monkeypatch):
    """A directory listing on NFS can lag; the exclusive create corrects it."""
    for i in range(3):
        tally.take_ticket(tmp_path, _run(i))
    monkeypatch.setattr(tally, "listing", lambda _d: iter(()))
    assert tally.take_ticket(tmp_path, _run(3)) == 4


def test_an_unwritten_ticket_reads_as_none(tmp_path, monkeypatch):
    monkeypatch.setattr(tally, "READ_PAUSE", 0)
    tally.take_ticket(tmp_path, _run(0))
    (tmp_path / "2").touch()  # created, its record not written yet
    assert tally.read_tickets(tmp_path, 2) == [_run(0), None]


@pytest.fixture
def warnings():
    messages: list[str] = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    yield messages
    logger.remove(sink)


@pytest.mark.parametrize("stray", ["notes.txt", "01", ".nfs000123"])
def test_a_file_that_is_not_a_ticket_stops_the_count(tmp_path, stray):
    for i in range(3):
        tally.take_ticket(tmp_path, _run(i))
    (tmp_path / stray).write_text("{}")
    with pytest.raises(ScutError, match=re.escape(f"holds {stray!r}, which is not a tally ticket")):
        tally.take_ticket(tmp_path, _run(3))
    assert not (tmp_path / "4").exists(), "a ticket was taken in a meddled directory"


def test_the_count_stops_at_the_first_stray_without_reading_the_rest(tmp_path, monkeypatch):
    """A directory a runaway loop filled with files is not read to the end."""
    read: list[str] = []

    def polluted(_directory):
        for name in ["1", "2", "junk-0", *(f"junk-{i}" for i in range(1, 100_000))]:
            read.append(name)
            yield name

    monkeypatch.setattr(tally, "listing", polluted)
    with pytest.raises(ScutError, match="'junk-0'"):
        tally.count_tickets(tmp_path)
    assert read == ["1", "2", "junk-0"]


def test_a_gap_is_warned_about(tmp_path, warnings):
    for i in range(3):
        tally.take_ticket(tmp_path, _run(i))
    assert warnings == []
    (tmp_path / "2").unlink()
    tally.take_ticket(tmp_path, _run(3))
    [warning] = warnings
    assert "has no ticket 2 below ticket 3" in warning


def test_a_listing_that_lags_is_not_meddling(tmp_path, monkeypatch, warnings):
    """A listing read while others take tickets can miss one that exists."""
    for i in range(3):
        tally.take_ticket(tmp_path, _run(i))
    monkeypatch.setattr(tally, "listing", lambda _d: iter(["1", "3"]))  # misses 2, which is there
    assert tally.take_ticket(tmp_path, _run(3)) == 4
    assert warnings == []


def test_a_meddled_directory_does_not_fail_the_run(campaign, monkeypatch):
    tasks, data = campaign
    stray = tasks.parent / "finished" / "arrays" / "900" / "stray"
    stray.parent.mkdir(parents=True)
    stray.write_text("")
    assert run_task(monkeypatch, tasks, data, 1, "900", 1) == 0


def test_claim_happens_once(tmp_path):
    assert tally.claim(tmp_path / "x" / "1")
    assert not tally.claim(tmp_path / "x" / "1")


def test_failures_are_counted_per_host_most_first():
    runs = [_run(1, 1, "cmp299"), _run(2, 0, "cmp100"), _run(3, 1, "cmp100"), _run(4, 2, "cmp299")]
    assert tally.failures_by_host(runs) == {"cmp299": 2, "cmp100": 1}


# --------------------------------------------------------------------------
# run_one on a "node"
# --------------------------------------------------------------------------


@pytest.fixture
def campaign(tmp_path) -> tuple[Path, TasksFile]:
    """A built sleeper campaign whose tasks `submit` has marked submitted."""
    tasks = build_sleeper(tmp_path, seconds=0.1, exp="lift")
    data: TasksFile = json.loads(tasks.read_text())
    for i, t in enumerate(data["tasks"]):
        t["status"], t["slurm_job_id"] = "submitted", f"900_{i}"
    tasks.write_text(json.dumps(data))
    return tasks, data


def run_task(
    monkeypatch, tasks: Path, data: TasksFile, position: int, array: str, size: int
) -> int:
    """Run task `position` (1-based) as a task of `array` would on a node."""
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", array)
    monkeypatch.setenv("SLURM_ARRAY_TASK_COUNT", str(size))
    t = data["tasks"][position - 1]
    ref = TaskRef(
        tasks_path=str(tasks), task_id=t["id"], position=position, total=len(data["tasks"])
    )
    try:
        return slurm.run_one(task_argv(t, data), t["run_dir"], ref)
    except slurm.RunFailedError as e:
        return e.exit_code


def kinds() -> list[str]:
    return sorted(a.kind for a in alerts.load_all())


def test_the_last_task_of_each_array_reports_it_and_the_last_of_all_the_campaign(
    campaign, monkeypatch
):
    tasks, data = campaign
    assert run_task(monkeypatch, tasks, data, 1, "900", 2) == 0
    assert kinds() == []
    run_task(monkeypatch, tasks, data, 2, "900", 2)
    [a] = alerts.load_all()
    assert (a.kind, a.severity) == ("array.finished", Severity.INFO)
    assert a.subject == f"lift#{tasks.parent.name}: tasks 1-2 of 4 finished, 0 failed"

    assert run_task(monkeypatch, tasks, data, 4, "901", 2) != 0  # b, arm y
    assert kinds() == ["array.finished"]
    run_task(monkeypatch, tasks, data, 3, "901", 2)
    assert kinds() == ["array.finished", "array.finished", "campaign.finished"]

    arrays = [a.detail for a in alerts.load_all() if isinstance(a.detail, ArrayFinished)]
    [second] = [d for d in arrays if d.array_job_id == "901"]
    assert second.what() == "tasks 3-4 of 4 finished, 1 failed"
    assert second.failed_by_host == {socket.gethostname(): 1}
    assert second.failed_run_dirs == [data["tasks"][3]["run_dir"]]
    failed = data["tasks"][3]
    assert second.failed_runs == [
        alerts.FailedRun(4, failed["program"], failed["factors"], failed["file"])
    ], "a mail names the factors and the input of what failed"
    assert max(a.severity for a in alerts.load_all() if a.kind == "array.finished") == (
        Severity.WARNING
    )

    [done] = [a for a in alerts.load_all() if a.kind == "campaign.finished"]
    assert done.key == f"campaign.finished:{tasks}:4", "not the key `scut submit` uses"
    assert done.severity == Severity.WARNING
    assert json.loads(tasks.read_text())["tasks"][0]["status"] == "submitted", (
        "the node wrote tasks.json"
    )


def test_a_task_that_runs_again_is_not_counted_twice_for_the_campaign(campaign, monkeypatch):
    tasks, data = campaign
    run_task(monkeypatch, tasks, data, 1, "900", 4)
    run_task(monkeypatch, tasks, data, 1, "901", 1)  # resubmitted alone
    run_task(monkeypatch, tasks, data, 2, "900", 4)
    run_task(monkeypatch, tasks, data, 3, "900", 4)
    assert "campaign.finished" not in kinds()
    run_task(monkeypatch, tasks, data, 4, "900", 4)
    assert "campaign.finished" in kinds()


def test_no_campaign_finished_while_tasks_are_pending(campaign, monkeypatch):
    """Tasks added by --extend after this round was submitted are still pending."""
    tasks, data = campaign
    pending = json.loads(tasks.read_text())
    pending["tasks"][0]["status"] = "pending"
    tasks.write_text(json.dumps(pending))
    for position in (2, 3, 4):
        run_task(monkeypatch, tasks, data, position, "900", 3)
    # The old total: 3 of 3 "done".
    ref = TaskRef(tasks_path=str(tasks), task_id=data["tasks"][0]["id"], position=1, total=3)
    t = data["tasks"][1]
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "902")
    monkeypatch.setenv("SLURM_ARRAY_TASK_COUNT", "1")
    slurm.run_one(task_argv(t, data), t["run_dir"], ref)
    assert "campaign.finished" not in kinds()


def test_the_array_mail_goes_out_from_the_node(campaign, monkeypatch):
    tasks, data = campaign
    settings.config_path().parent.mkdir(parents=True)
    settings.config_path().write_text('[mail]\nto = "me@example.org"\nmin_severity = "info"\n')
    monkeypatch.setattr("scut.alerts.channels.shutil.which", lambda _: "/bin/mail")
    mails: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(argv, **kw):
        if argv[0] == "/bin/mail":
            mails.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real_run(argv, **kw)

    monkeypatch.setattr("scut.alerts.channels.subprocess.run", fake_run)
    run_task(monkeypatch, tasks, data, 1, "900", 1)
    assert mails == [
        [
            "/bin/mail",
            "-s",
            f"lift#{tasks.parent.name}: tasks 1-1 of 4 finished, 0 failed",
            "me@example.org",
        ]
    ]


def test_a_broken_report_does_not_fail_the_run(campaign, monkeypatch):
    tasks, data = campaign

    def broken(*_args, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(tally, "take_ticket", broken)
    assert run_task(monkeypatch, tasks, data, 1, "900", 1) == 0


def test_without_a_ref_nothing_is_reported(campaign, monkeypatch):
    """A job queued by an older scut calls run_one(argv, run_dir)."""
    tasks, data = campaign
    monkeypatch.setenv("SLURM_ARRAY_JOB_ID", "900")
    monkeypatch.setenv("SLURM_ARRAY_TASK_COUNT", "1")
    t = data["tasks"][0]
    assert slurm.run_one(task_argv(t, data), t["run_dir"]) == 0
    assert not (tasks.parent / "finished").exists()
