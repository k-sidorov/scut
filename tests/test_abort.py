"""``scut abort``: cancel a campaign's Slurm arrays and record that it was given up on."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_submit import _campaign_of

from scut import abort, cli, host
from scut.config import Refusal, ScutError
from scut.submit import common, slurm


class FakeSlurm:
    """Stands in for scancel, scontrol and squeue; records every call."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.scancel_code = 0
        self.queue: list[str] = []  # what squeue still lists, after a scancel

    def run(self, argv, **_kw):
        self.calls.append(list(argv))
        if argv[0] == "scancel":
            return subprocess.CompletedProcess(argv, self.scancel_code, "", "scancel: error")
        if argv[0] == "squeue":
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.queue), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def of(self, program: str) -> list[list[str]]:
        return [c for c in self.calls if c[0] == program]


@pytest.fixture
def fake(monkeypatch) -> FakeSlurm:
    f = FakeSlurm()
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setattr(subprocess, "run", f.run)
    return f


def _queued(tasks: Path, statuses: dict[int, str], jobs: dict[int, str]) -> None:
    """Set the status (and job id) of the tasks at these positions."""
    data = json.loads(tasks.read_text())
    for i, status in statuses.items():
        data["tasks"][i]["status"] = status
    for i, job in jobs.items():
        data["tasks"][i]["slurm_job_id"] = job
    tasks.write_text(json.dumps(data))


def _statuses(tasks: Path) -> list[str]:
    return [t["status"] for t in json.loads(tasks.read_text())["tasks"]]


@pytest.fixture
def campaign(tmp_path) -> Path:
    """Five tasks: one done, one failed, two queued in array 100 and 200, one pending."""
    tasks = _campaign_of(tmp_path, 5)
    _queued(
        tasks,
        {0: "done", 1: "failed", 2: "submitted", 3: "submitted", 4: "pending"},
        {0: "100_0", 1: "100_1", 2: "100_2", 3: "200_0"},
    )
    return tasks


def test_abort_cancels_each_array_once_and_records_it(campaign, fake):
    assert cli.main(["abort", str(campaign), "--reason", "solver crashes"]) == 0

    assert fake.of("scancel") == [["scancel", "100", "200"]], "arrays, not tasks"
    # Mail is turned off before the cancel, or the cancel would send it.
    assert fake.calls.index(fake.of("scontrol")[0]) < fake.calls.index(fake.of("scancel")[0])
    assert [c[2] for c in fake.of("scontrol")] == ["JobId=100", "JobId=200"]
    assert _statuses(campaign) == ["done", "failed", "aborted", "aborted", "aborted"]
    record = abort.read(campaign)
    assert record is not None
    assert (record.reason, record.arrays, record.tasks) == ("solver crashes", ["100", "200"], 3)


def test_what_finished_before_the_abort_keeps_its_result(campaign, fake):
    """The failures that made the user abort are the evidence: a task whose
    outcome.json is there is settled from it, not thrown away as aborted."""
    data = json.loads(campaign.read_text())
    run_dir = Path(data["tasks"][2]["run_dir"])
    run_dir.mkdir(parents=True)
    (run_dir / "outcome.json").write_text(json.dumps({"exit_code": 1, "signal": None}))

    assert cli.main(["abort", str(campaign)]) == 0

    assert _statuses(campaign) == ["done", "failed", "failed", "aborted", "aborted"]


def test_dry_run_changes_nothing(campaign, fake, capsys):
    before = campaign.read_text()
    assert cli.main(["abort", str(campaign), "--dry-run", "--json"]) == 0

    out = json.loads(capsys.readouterr().out)
    assert (out["dry_run"], out["arrays"], out["cancelled"], out["never_submitted"]) == (
        True,
        ["100", "200"],
        2,
        1,
    )
    assert fake.calls == []
    assert campaign.read_text() == before
    assert abort.read(campaign) is None


def test_a_failed_scancel_records_nothing_so_that_a_rerun_is_the_retry(campaign, fake):
    fake.scancel_code, fake.queue = 1, ["100_2"]
    with pytest.raises(ScutError, match="still lists arrays 100"):
        abort.abort(campaign)
    assert abort.read(campaign) is None
    assert "submitted" in _statuses(campaign)

    fake.scancel_code, fake.queue = 0, []
    assert cli.main(["abort", str(campaign)]) == 0
    assert abort.read(campaign) is not None


def test_an_array_that_ended_meanwhile_is_not_a_failure(campaign, fake):
    """scancel exits nonzero for a job id that is gone; the queue decides."""
    fake.scancel_code, fake.queue = 1, []
    assert cli.main(["abort", str(campaign)]) == 0
    assert _statuses(campaign)[2] == "aborted"


def test_aborting_twice_cancels_nothing_the_second_time(campaign, fake, capsys):
    assert cli.main(["abort", str(campaign), "--reason", "first"]) == 0
    first = (campaign.parent / abort.ABORT_FILE).read_text()
    fake.calls.clear()

    assert cli.main(["abort", str(campaign), "--reason", "second"]) == 0

    assert fake.calls == []
    assert (campaign.parent / abort.ABORT_FILE).read_text() == first
    assert "already aborted" in capsys.readouterr().out


def test_arrays_go_to_scancel_in_batches(tmp_path, request):
    tasks = _campaign_of(
        tmp_path, 3
    )  # before `fake`, which replaces the subprocess.run that build uses
    fake = request.getfixturevalue("fake")
    n = abort.SCANCEL_BATCH + 1
    data = json.loads(tasks.read_text())
    data["tasks"] = [
        {**data["tasks"][0], "id": f"t{i}", "status": "submitted", "slurm_job_id": f"{i + 1}_0"}
        for i in range(n)
    ]
    tasks.write_text(json.dumps(data))

    assert cli.main(["abort", str(tasks)]) == 0

    assert [len(c) - 1 for c in fake.of("scancel")] == [abort.SCANCEL_BATCH, 1]


def test_an_array_an_interrupted_submit_could_not_record_is_cancelled_too(campaign, fake):
    unrecorded = campaign.parent / "unrecorded"
    unrecorded.mkdir()
    pending = json.loads(campaign.read_text())["tasks"][4]["id"]
    (unrecorded / "300.json").write_text(
        json.dumps({"array": "300", "name": "x", "at": "t", "jobs": {pending: "300_0"}})
    )
    assert cli.main(["abort", str(campaign)]) == 0
    assert fake.of("scancel") == [["scancel", "100", "200", "300"]]


def test_an_aborted_campaign_is_not_submitted_extended_or_run(
    campaign, fake, tmp_path, monkeypatch
):
    assert cli.main(["abort", str(campaign)]) == 0

    with pytest.raises(Refusal, match="was aborted") as r:
        slurm.submit(campaign)
    assert "scut build" in (r.value.remedy or "")
    config = tmp_path / "sweep.toml"
    assert cli.main(["build", str(config), f"-Droot={tmp_path}", "--extend", str(campaign)]) != 0
    monkeypatch.setattr(host, "has_slurm", lambda: False)
    assert cli.main(["submit", "--local", str(campaign)]) != 0
    assert _statuses(campaign) == ["done", "failed", "aborted", "aborted", "aborted"]


def test_status_says_so(campaign, fake, capsys):
    assert cli.main(["abort", str(campaign), "--reason", "bad seeds"]) == 0
    capsys.readouterr()

    assert cli.main(["status", str(campaign), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["counts"] == {"done": 1, "failed": 1, "aborted": 3}
    assert out["aborted"]["reason"] == "bad seeds"
    assert cli.main(["status", str(campaign)]) == 0
    assert "was aborted" in capsys.readouterr().out


def test_a_machine_without_slurm_is_refused(campaign, monkeypatch):
    monkeypatch.setattr(host, "has_slurm", lambda: False)
    assert cli.main(["abort", str(campaign)]) != 0
    assert abort.read(campaign) is None


def test_a_locked_task_set_is_left_alone(campaign, fake):
    with common.task_lock(campaign) as held:
        assert held
        assert cli.main(["abort", str(campaign)]) == common.LOCKED
    assert fake.calls == []
    assert abort.read(campaign) is None


def test_a_record_keeps_what_a_newer_scut_wrote():
    rec = abort.AbortRecord.from_json({"at": "t", "arrays": ["1"], "tasks": 2, "new": {"a": 1}})
    assert rec.to_json()["new"] == {"a": 1}
    assert abort.AbortRecord.from_json({}).arrays == []


def test_array_of_a_job_id():
    assert [abort.array_of(j) for j in ("12_7", "12")] == ["12", "12"]
