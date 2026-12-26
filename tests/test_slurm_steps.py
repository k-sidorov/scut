"""Tasks that exit 0 while Slurm ends a step of their job OUT_OF_MEMORY (#100).

``sacct`` is never run: its output is recorded text (the issue's, from Monash
M3) fed to a fake, which also counts the calls, since how often the controller
is asked is under test as much as what is read from it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_postprocess import build, hook_config, kinds, node, read, run_local
from test_snapshot import NOW, Clock, FakeSlurm, task, view, write_campaign

from scut import alerts, halt, postprocess, slurm_steps
from scut.alerts.details import OomRun, PostprocessEnded
from scut.snapshot import views
from scut.snapshot.poller import Poller
from scut.submit import slurm
from scut.tui import MIN_INTERVAL, text
from scut.wrap import create_halt

#: The issue's ``sacct`` rows for task 15 (header and job row as Slurm prints them),
#: in the parsable form scut asks for.  Task 16 is the same job, clean.
ISSUE = """\
64456331_15|FAILED
64456331_15.batch|FAILED
64456331_15.0|OUT_OF_MEMORY
64456331_16|COMPLETED
64456331_16.batch|COMPLETED
64456331_16.0|COMPLETED
64456331_[17-18]|PENDING
"""

ERR = (
    "some program output\n"
    "slurmstepd: error: Detected 37 oom_kill events in StepId=64456331.0. "
    "Some of the step tasks have been OOM Killed.\n"
)


class Sacct:
    """A ``sacct`` that answers `text` (or fails), and counts its calls."""

    def __init__(self, text: str = "", code: int = 0, stderr: str = "") -> None:
        self.text, self.code, self.stderr = text, code, stderr
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.code, self.text, self.stderr)


# --------------------------------------------------------------------------
# reading what sacct says
# --------------------------------------------------------------------------


def test_steps_are_read_from_their_rows_and_the_jobs_own_row_is_not():
    got = slurm_steps.parse_steps(ISSUE)
    assert got == {
        "64456331_15": {"batch": "FAILED", "0": "OUT_OF_MEMORY"},
        "64456331_16": {"batch": "COMPLETED", "0": "COMPLETED"},
    }, "the job's own State (FAILED) says nothing of why; a pending array has no steps"


@pytest.mark.parametrize(
    ("state", "oom"),
    [
        ("OUT_OF_MEMORY", True),
        ("OUT_OF_MEMORY and more words", True),
        ("COMPLETED", False),
        ("FAILED", False),
        ("OUT_OF_ME+", False),  # a cut State: it is asked for wide enough not to be
        ("", False),
    ],
)
def test_only_out_of_memory_counts(state, oom):
    assert slurm_steps.is_oom(state) is oom


def test_the_question_is_about_steps_and_wide_enough_for_the_state():
    fake = Sacct(ISSUE)
    answer = slurm_steps.query(fake, ["64456331_15", "64456331_16"])
    assert answer.error is None
    (argv,) = fake.calls
    assert "-X" not in argv, "-X leaves the steps out"
    assert "--allocations" not in argv
    assert "--format=JobID,State%30" in argv
    assert argv[2] == "64456331_15,64456331_16"


def test_many_jobs_are_asked_in_chunks():
    fake = Sacct("")
    ids = [f"7_{i}" for i in range(slurm_steps.CHUNK * 2 + 1)]
    assert slurm_steps.query(fake, ids).error is None
    assert len(fake.calls) == 3


def test_a_failing_sacct_is_asked_again_and_each_failure_is_logged(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("scut.slurm_steps.time.sleep", sleeps.append)
    answers = [subprocess.CompletedProcess([], 1, "", "slurm_load_jobs error: timeout\n")]
    answers.append(subprocess.CompletedProcess([], 0, ISSUE, ""))

    def flaky(argv):
        return answers.pop(0)

    got = slurm_steps.query(flaky, ["64456331_15"], attempts=3, pause=2.0)
    assert got.error is None
    assert "64456331_15" in got.states
    assert sleeps == [2.0]


def test_a_sacct_that_keeps_failing_says_what_it_answered(monkeypatch):
    monkeypatch.setattr("scut.slurm_steps.time.sleep", lambda _s: None)
    fake = Sacct(code=1, stderr="slurm_load_jobs error: timeout\n")
    got = slurm_steps.query(fake, ["7_0"], attempts=3)
    assert len(fake.calls) == 3
    assert got.error == "unavailable: sacct exited 1: slurm_load_jobs error: timeout"


def test_no_sacct_on_the_machine_is_not_asked_twice():
    def missing(argv):
        raise FileNotFoundError(argv[0])

    got = slurm_steps.query(missing, ["7_0"], attempts=3)
    assert got.error == "unavailable: no sacct on PATH"


def test_the_oom_events_come_from_the_tasks_log(tmp_path):
    tasks = tmp_path / "tasks.json"
    logs = tmp_path / "slurmlogs"
    logs.mkdir()
    (logs / "64456331_15_0_log.err").write_text(ERR)
    (logs / "64456331_16_0_log.err").write_text("nothing\n")
    assert slurm_steps.oom_kill_events(tasks, "64456331_15") == 37
    assert slurm_steps.oom_kill_events(tasks, "64456331_16") is None
    assert slurm_steps.oom_kill_events(tasks, "64456331_17") is None, "no log at all"


def test_a_huge_log_is_read_from_its_end(tmp_path):
    logs = tmp_path / "slurmlogs"
    logs.mkdir()
    (logs / "9_1_0_log.err").write_text("x" * (slurm_steps.LOG_TAIL_BYTES * 2) + ERR)
    assert slurm_steps.oom_kill_events(tmp_path / "tasks.json", "9_1") == 37


# --------------------------------------------------------------------------
# the hook's check, and the file it leaves
# --------------------------------------------------------------------------


def campaign(n: int = 3, **statuses: str) -> Any:
    """A TasksFile of `n` tasks in one array 64456331, done unless `statuses` says."""
    return {
        "tasks": [
            task(
                f"p/arm=x/s/i{i}",
                status=statuses.get(str(i), "done"),
                job=f"64456331_{i}",
                exit_code=0,
            )
            for i in range(n)
        ]
    }


def test_a_done_task_with_an_oom_step_is_reported_and_stays_done(tmp_path):
    (tmp_path / "slurmlogs").mkdir()
    (tmp_path / "slurmlogs" / "64456331_1_0_log.err").write_text(ERR)
    rows = "64456331_1.0|OUT_OF_MEMORY\n64456331_1.batch|FAILED\n64456331_0.0|COMPLETED\n"
    data = campaign()
    report = slurm_steps.check(data, tmp_path / "tasks.json", 2, run=Sacct(rows))
    assert report.ok
    assert (report.arrays, report.checked) == (["64456331"], 3)
    (found,) = report.oom
    assert found.position == 2, "1-based, as an alert and the viewer number tasks"
    assert found.slurm_step_states == {"0": "OUT_OF_MEMORY", "batch": "FAILED"}
    assert found.oom_kill_events == 37
    assert [t["status"] for t in data["tasks"]] == ["done"] * 3, "reported, not changed"


def test_only_tasks_that_exited_zero_are_asked_about(tmp_path):
    data = campaign(4, **{"1": "failed", "2": "submitted"})
    fake = Sacct("")
    slurm_steps.check(data, tmp_path / "tasks.json", 1, run=fake)
    (argv,) = fake.calls
    assert argv[2] == "64456331_0,64456331_3"


def test_a_campaign_with_no_slurm_job_is_not_asked(tmp_path):
    fake = Sacct("")
    report = slurm_steps.check(
        {"tasks": [task("p/a/s/i", status="done", exit_code=0)]},  # type: ignore[typeddict-item]
        tmp_path / "tasks.json",
        1,
        run=fake,
    )
    assert fake.calls == []
    assert report == slurm_steps.StepsReport(1, "ok", [], 0, [])


def test_an_unreadable_sacct_is_not_an_all_clear(tmp_path, monkeypatch):
    monkeypatch.setattr("scut.slurm_steps.time.sleep", lambda _s: None)
    report = slurm_steps.check(
        campaign(), tmp_path / "tasks.json", 1, run=Sacct(code=1, stderr="no route")
    )
    assert not report.ok
    assert report.sacct.startswith("unavailable: sacct exited 1")
    assert report.oom == []


def test_the_record_round_trips_and_keeps_what_a_later_scut_added(tmp_path):
    record = slurm_steps.StepsReport(
        3,
        "ok",
        ["64456331"],
        18,
        [slurm_steps.OomTask("p/a/s/i15", 16, "64456331_15", {"0": "OUT_OF_MEMORY"}, 37)],
        unknown={"from_the_future": [1]},
    )
    again = slurm_steps.StepsReport.from_json(json.loads(json.dumps(record.to_json())))
    assert again == record


def test_the_newest_readable_record_is_the_one_read(tmp_path):
    tasks = tmp_path / "tasks.json"
    assert slurm_steps.read_newest(tasks) is None, "no postprocess/ at all"
    for generation, sacct in [(1, "ok"), (2, "unavailable: x"), (3, "ok")]:
        postprocess.generation_dir(tasks, generation).mkdir(parents=True)
        slurm_steps.write(tasks, slurm_steps.StepsReport(generation, sacct, [], 0, []))
    slurm_steps.path(tasks, 3).write_text("{ half written")
    newest = slurm_steps.read_newest(tasks)
    assert newest is not None
    assert newest.generation == 2, "an unreadable file is passed over, not an error"


# --------------------------------------------------------------------------
# the hook job
# --------------------------------------------------------------------------


@pytest.fixture
def finished(tmp_path, monkeypatch):
    """test_postprocess's campaign whose tasks have all run (locally), now given
    Slurm job ids, as a hook job finds one: its tasks are done, and Slurm has them."""
    monkeypatch.setattr(slurm, "SETTLE_PAUSE", 0)
    monkeypatch.setattr(slurm_steps, "PAUSE", 0)
    tasks = build(tmp_path, hook_config())
    data = read(tasks)
    hook = data.pop("postprocess")
    tasks.write_text(json.dumps(data))
    assert run_local(tasks) == 0
    data = read(tasks)
    data["postprocess"] = hook
    for i, t in enumerate(data["tasks"]):
        t["slurm_job_id"] = f"64456331_{i}"
    tasks.write_text(json.dumps(data))
    return tasks


def hook(tasks: Path) -> int:
    argv, directory, tasks_path, generation = node(tasks)
    return slurm.run_postprocess(argv, directory, tasks_path, generation)


def alert_of_hook() -> alerts.Alert | None:
    found = [a for a in alerts.load_all() if a.kind.startswith("postprocess.")]
    return found[-1] if found else None


OOM_ON_SECOND = "64456331_1.0|OUT_OF_MEMORY\n64456331_0.0|COMPLETED\n"


def test_the_hook_records_the_oom_and_says_so_in_its_alert(finished, monkeypatch):
    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct(OOM_ON_SECOND))
    assert hook(finished) == 0
    generation = finished.parent / "postprocess" / "1"
    record = json.loads((generation / slurm_steps.FILE).read_text())
    assert record["sacct"] == "ok"
    assert [t["position"] for t in record["oom"]] == [2]
    assert record["oom"][0]["slurm_step_states"] == {"0": "OUT_OF_MEMORY"}
    assert (generation / "out.txt").exists(), "the user's command ran all the same"
    alert = alert_of_hook()
    assert alert is not None
    assert alert.kind == "postprocess.finished"
    assert alert.severity == alerts.Severity.WARNING
    assert isinstance(alert.detail, PostprocessEnded)
    assert alert.detail.oom == [OomRun(2, "64456331_1", None)]
    assert "1 task had OOM kills although they exited 0" in alert.detail.what()


def test_a_clean_campaign_keeps_its_quiet_info_alert(finished, monkeypatch):
    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct("64456331_0.0|COMPLETED\n"))
    hook(finished)
    alert = alert_of_hook()
    assert alert is not None
    assert alert.severity == alerts.Severity.INFO
    assert isinstance(alert.detail, PostprocessEnded)
    assert alert.detail.oom == []
    record = json.loads((finished.parent / "postprocess" / "1" / slurm_steps.FILE).read_text())
    assert (record["sacct"], record["oom"], record["checked"]) == ("ok", [], 2)


def test_a_failing_command_still_reports_the_oom_and_stays_an_error(finished, monkeypatch):
    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct(OOM_ON_SECOND))
    data = read(finished)
    data["postprocess"]["command"] = ["python3", "-c", "raise SystemExit(3)"]
    finished.write_text(json.dumps(data))
    with pytest.raises(slurm.RunFailedError):
        hook(finished)
    alert = alert_of_hook()
    assert alert is not None
    assert alert.kind == "postprocess.failed"
    assert alert.severity == alerts.Severity.ERROR
    assert isinstance(alert.detail, PostprocessEnded)
    assert alert.detail.oom_total == 1


def test_the_record_is_on_disk_before_the_command_runs(finished, monkeypatch):
    """So that a hook killed in a long command has still told ``status``."""
    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct(OOM_ON_SECOND))
    argv, directory, tasks_path, generation = node(finished)
    data = read(finished)
    probe = (
        "import pathlib, sys; "
        "pathlib.Path(sys.argv[1], 'seen.txt').write_text("
        "str(pathlib.Path(sys.argv[1], 'slurm_steps.json').exists()))"
    )
    data["postprocess"]["command"] = ["python3", "-c", probe, "${postprocess_dir}"]
    finished.write_text(json.dumps(data))
    argv, directory, tasks_path, generation = node(finished)
    slurm.run_postprocess(argv, directory, tasks_path, generation)
    assert (Path(directory) / "seen.txt").read_text() == "True"


def test_an_unreadable_sacct_does_not_stop_the_hook(finished, monkeypatch):
    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct(code=1, stderr="no route"))
    assert hook(finished) == 0
    generation = finished.parent / "postprocess" / "1"
    assert (generation / "out.txt").exists()
    record = json.loads((generation / slurm_steps.FILE).read_text())
    assert record["sacct"].startswith("unavailable: sacct exited 1")
    assert kinds() == ["postprocess.finished"]


def test_a_check_that_blows_up_does_not_stop_the_hook(finished, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(slurm_steps, "check", boom)
    assert hook(finished) == 0
    assert (finished.parent / "postprocess" / "1" / "out.txt").exists()
    assert not (finished.parent / "postprocess" / "1" / slurm_steps.FILE).exists()


def summary_only(tasks: Path) -> None:
    data = read(tasks)
    data["postprocess"] = {"summary": True}
    tasks.write_text(json.dumps(data))


def test_a_summary_only_hook_speaks_only_when_it_found_something(finished, monkeypatch):
    summary_only(finished)
    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct("64456331_0.0|COMPLETED\n"))
    assert hook(finished) == 0
    assert kinds() == [], "an alert for every campaign's summary would be noise"

    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct(OOM_ON_SECOND))
    assert hook(finished) == 0
    alert = alert_of_hook()
    assert alert is not None
    assert (alert.kind, alert.severity) == ("postprocess.finished", alerts.Severity.WARNING)
    assert (finished.parent / "postprocess" / "latest").readlink() == Path("2")


def test_a_hook_cancelled_on_purpose_stays_quiet_about_oom_too(finished, monkeypatch):
    summary_only(finished)
    monkeypatch.setattr(slurm_steps, "run_sacct", Sacct(OOM_ON_SECOND))
    argv, directory, tasks_path, generation = node(finished)
    data = read(finished)
    postprocess.record(data, generation, job_id="9", after=[])
    data["postprocess_runs"][-1]["cancelled"] = True
    finished.write_text(json.dumps(data))
    slurm.run_postprocess(argv, directory, tasks_path, generation)
    assert kinds() == []


def test_a_halted_campaign_is_not_asked_about(finished, monkeypatch):
    fake = Sacct(OOM_ON_SECOND)
    monkeypatch.setattr(slurm_steps, "run_sacct", fake)
    create_halt(halt.path(finished), [], when="start", task_id=None, run_dir=finished.parent)
    hook(finished)
    assert fake.calls == []
    assert not (finished.parent / "postprocess" / "1" / slurm_steps.FILE).exists()


# --------------------------------------------------------------------------
# what status shows
# --------------------------------------------------------------------------


def test_a_done_task_with_an_oom_job_is_done_and_says_oom():
    t = task("p/arm=x/s/a", status="done", job="9_0", exit_code=0)

    def seen(tk, jobs):
        return views.task_view(
            0, tk, outcome=None, queue=None, acct={}, local_running={}, now=NOW, oom_jobs=jobs
        )

    assert (seen(t, {"9_0"}).state, seen(t, {"9_0"}).detail, seen(t, {"9_0"}).oom) == (
        "done",
        "oom",
        True,
    )
    assert (seen(t, {"9_1"}).detail, seen(t, set()).oom) == ("", False)
    failed = task("p/arm=x/s/b", status="failed", job="9_0", exit_code=2)
    assert not seen(failed, {"9_0"}).oom, "a task that failed has a reason of its own"


def done_campaign(tmp_path: Path, n: int = 4) -> Path:
    tasks = [task(f"p/arm=x/s/i{i}", status="done", job=f"900_{i}", exit_code=0) for i in range(n)]
    return write_campaign(tmp_path, tasks)


def asked_poller(path: Path, fake: FakeSlurm) -> tuple[Poller, Clock]:
    clock = Clock()
    return Poller(path, slurm=True, runner=fake, monotonic=clock), clock


def test_status_asks_sacct_once_and_counts_the_oom_tasks(tmp_path):
    path = done_campaign(tmp_path)
    fake = FakeSlurm(
        squeue="", sacct="900_2.0|OUT_OF_MEMORY\n900_2.batch|FAILED\n900_0.0|COMPLETED\n"
    )
    poller, clock = asked_poller(path, fake)
    snap = poller.refresh()
    assert snap.effective == {"done": 4}, "still done: one state, not a failure"
    assert snap.oom == 1
    assert view(snap, "p/arm=x/s/i2").oom
    assert not view(snap, "p/arm=x/s/i0").oom
    assert fake.count("sacct") == 1, "one batched call, never one per task"
    argv = next(a for a in fake.calls if a[0] == "sacct")
    assert argv[2] == "900_0,900_1,900_2,900_3"
    assert "done 4 (1 oom)" in text.counts_line(snap)
    assert snap.to_json()["oom"] == 1

    clock.t += MIN_INTERVAL
    poller.refresh()
    assert fake.count("sacct") == 1, "each job is asked about once per session"


def test_status_does_not_write_the_campaign(tmp_path):
    path = done_campaign(tmp_path)
    before = path.read_bytes()
    poller, _ = asked_poller(path, FakeSlurm(sacct="900_2.0|OUT_OF_MEMORY\n"))
    poller.refresh()
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tasks.json"]


def test_a_task_still_in_the_queue_is_not_asked_about_yet(tmp_path):
    path = done_campaign(tmp_path, 2)
    fake = FakeSlurm(squeue="900_1|RUNNING|None|gpu-01|0:10\n", sacct="900_0.0|OUT_OF_MEMORY\n")
    poller, _ = asked_poller(path, fake)
    poller.refresh()
    argv = next(a for a in fake.calls if a[0] == "sacct")
    assert argv[2] == "900_0", "its step is still ending: later"


def test_the_hooks_record_answers_for_its_arrays_without_a_sacct(tmp_path):
    path = done_campaign(tmp_path)
    postprocess.generation_dir(path, 1).mkdir(parents=True)
    slurm_steps.write(
        path,
        slurm_steps.StepsReport(
            1,
            "ok",
            ["900"],
            4,
            [slurm_steps.OomTask("p/arm=x/s/i1", 2, "900_1", {"0": "OUT_OF_MEMORY"}, 5)],
        ),
    )
    fake = FakeSlurm()
    poller, _ = asked_poller(path, fake)
    snap = poller.refresh()
    assert fake.count("sacct") == 0
    assert snap.oom == 1
    assert view(snap, "p/arm=x/s/i1").oom


def test_a_record_of_a_sacct_that_failed_does_not_count_as_an_all_clear(tmp_path):
    path = done_campaign(tmp_path)
    postprocess.generation_dir(path, 1).mkdir(parents=True)
    slurm_steps.write(path, slurm_steps.StepsReport(1, "unavailable: x", ["900"], 0, []))
    fake = FakeSlurm(sacct="900_3.0|OUT_OF_MEMORY\n")
    poller, _ = asked_poller(path, fake)
    assert poller.refresh().oom == 1
    assert fake.count("sacct") == 1


def test_tasks_of_a_newer_array_than_the_record_are_asked_about(tmp_path):
    tasks = [
        task("p/arm=x/s/old", status="done", job="900_0", exit_code=0),
        task("p/arm=x/s/new", status="done", job="901_0", exit_code=0),
    ]
    path = write_campaign(tmp_path, tasks)
    postprocess.generation_dir(path, 1).mkdir(parents=True)
    slurm_steps.write(path, slurm_steps.StepsReport(1, "ok", ["900"], 1, []))
    fake = FakeSlurm(sacct="901_0.0|OUT_OF_MEMORY\n")
    poller, _ = asked_poller(path, fake)
    snap = poller.refresh()
    assert next(a for a in fake.calls if a[0] == "sacct")[2] == "901_0"
    assert snap.oom == 1
    assert view(snap, "p/arm=x/s/new").oom


def test_a_machine_without_slurm_asks_nothing(tmp_path):
    path = done_campaign(tmp_path)
    fake = FakeSlurm()
    snap = Poller(path, slurm=False, runner=fake).refresh()
    assert fake.calls == []
    assert snap.oom == 0


def test_no_oom_leaves_the_counts_line_as_it_was(tmp_path):
    snap = Poller(done_campaign(tmp_path), slurm=False, runner=FakeSlurm()).refresh()
    assert text.counts_line(snap) == "done 4"


# --------------------------------------------------------------------------
# what the alert says
# --------------------------------------------------------------------------


def ended(total: int = 2, listed: int = 2) -> PostprocessEnded:
    runs = [OomRun(15 + i, f"64456331_{15 + i}", 37 if i == 0 else None) for i in range(listed)]
    return PostprocessEnded(
        outcome="finished", generation=1, exit_code=0, directory="/d", oom=runs, oom_total=total
    )


def test_the_detail_round_trips_and_a_plain_one_is_as_it_was():
    detail = ended()
    assert PostprocessEnded.from_json(json.loads(json.dumps(detail.to_json()))) == detail
    plain = PostprocessEnded(outcome="finished", generation=1, exit_code=0, directory="/d")
    assert "oom" not in plain.to_json(), "an alert without findings is byte for byte as before"
    assert plain.what() == "postprocess landed (generation 1)"


def test_a_damaged_or_newer_oom_list_is_read_leniently():
    record = {
        "outcome": "finished",
        "oom": [{"position": 3, "slurm_job_id": "9_2"}, {"position": "x"}, "junk"],
        "oom_total": 7,
        "later": 1,
    }
    detail = PostprocessEnded.from_json(record)
    assert detail.oom == [OomRun(3, "9_2", None)]
    assert detail.oom_total == 7
    assert detail.unknown == {"later": 1}
    assert PostprocessEnded.from_json({"oom": "x"}).oom == []


def test_the_alert_says_which_tasks_and_how_many_more():
    detail = ended(total=25, listed=2)
    assert (
        detail.what()
        == "postprocess landed (generation 1); 25 tasks had OOM kills although they exited 0"
    )
    lines = detail.lines()
    assert "  task 15 (job 64456331_15, 37 oom_kill events)" in lines
    assert "  task 16 (job 64456331_16)" in lines
    assert lines[-1] == "  ... and 23 more"


def test_the_emitter_lists_a_bounded_number_of_tasks(tmp_path):
    runs = [OomRun(i, f"9_{i}") for i in range(1, 31)]
    alert = alerts.postprocess_ended(
        tmp_path / "tasks.json", 1, {"exit_code": 0, "signal": None}, tmp_path, runs
    )
    assert alert is not None
    assert isinstance(alert.detail, PostprocessEnded)
    assert (len(alert.detail.oom), alert.detail.oom_total) == (alerts.emitters.OOM_LISTED, 30)
