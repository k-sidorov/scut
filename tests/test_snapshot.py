"""The campaign snapshot behind ``status``, ``status --watch`` and ``view``.

Slurm is never asked: ``squeue``/``sacct`` output is recorded text, fed to a
fake runner that also counts the calls, since the load on a cluster's
controller is one of the things under test.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from test_schedule import build_sleeper, tasks_of

from scut import cli
from scut import clock as scut_clock
from scut.selection import TaskSelection
from scut.snapshot import poller as poller_module
from scut.snapshot import views
from scut.snapshot.model import (
    AcctRow,
    Arm,
    Backlog,
    Colocation,
    Loading,
    QueueRow,
    Snapshot,
    TaskView,
)
from scut.snapshot.outcomes import OutcomeCache, OutcomeReader
from scut.snapshot.poller import Poller, parse_sacct, parse_squeue
from scut.submit import local, slurm
from scut.tui import MIN_INTERVAL, details, text

NOW = datetime(2026, 10, 28, 14, 0, 0, tzinfo=timezone(timedelta(hours=1)))


def task(tid: str, arm: str = "x", status: str = "pending", **extra) -> Any:  # a partial Task
    """A partial Task: what the snapshot reads of one."""
    program = tid.partition("/")[0]
    return {
        "id": tid,
        "program": program,
        "factors": {"arm": arm},
        "status": status,
        "slurm_job_id": extra.pop("job", None),
        "run_dir": extra.pop("run_dir", f"/nonexistent/{tid}"),
        **extra,
    }


def view(snap: Snapshot, tid: str) -> TaskView:
    return next(v for v in snap.tasks if v.id == tid)


SQUEUE = """\
900_0|RUNNING|None|gpu-07|1:02:03
900_1|PENDING|Priority||0:00
900_2|PENDING|QOSMaxSubmitJobPerUserLimit||0:00
555|RUNNING|None|cpu-01|10:00
"""


def test_parse_squeue_keeps_reasons_of_waiting_jobs_only():
    rows = parse_squeue(SQUEUE)
    assert rows["900_0"] == QueueRow("RUNNING", "", "gpu-07", "1:02:03")
    assert rows["900_2"].reason == "QOSMaxSubmitJobPerUserLimit"
    assert len(rows) == 4


def test_parse_sacct_drops_steps():
    text_ = "900_3|TIMEOUT|gpu-01|02:00:00|0:15\n900_3.batch|CANCELLED|gpu-01|02:00:00|0:15\n"
    assert parse_sacct(text_) == {"900_3": AcctRow("TIMEOUT", "gpu-01", "02:00:00", "0:15")}


@pytest.mark.parametrize(
    ("state", "kind"),
    [
        ("TIMEOUT", "timeout"),
        ("OUT_OF_MEMORY", "oom"),
        ("NODE_FAIL", "node_fail"),
        ("CANCELLED by 12345", "cancelled"),
        ("COMPLETED", "unknown"),
    ],
)
def test_missing_kind_from_sacct_state(state, kind):
    assert views.missing_kind(AcctRow(state, "", "", "")) == kind


def test_rows_with_r_count_as_the_quota_does(monkeypatch):
    """One `squeue -r` row per job is what `current_submitted_count` adds up
    from the compressed rows: the snapshot needs no second call for the quota."""
    compressed = "900_0\n900_[1-4%2]\n555\n"
    expanded = "\n".join(
        f"{j}|PENDING|Priority||0:00" for j in ["900_0", *(f"900_{i}" for i in range(1, 5)), "555"]
    )

    def fake(argv, **_kw):
        return subprocess.CompletedProcess(argv, 0, compressed, "")

    monkeypatch.setattr(subprocess, "run", fake)
    assert slurm.current_submitted_count() == len(parse_squeue(expanded))


def test_effective_states_one_of_each(tmp_path, monkeypatch):
    tasks = [
        task("p/arm=x/s/a"),
        task("p/arm=y/s/a", "y", interrupted=True, last_exit_code=-15),
        task("p/arm=x/s/b", status="pending"),
        task("p/arm=y/s/b", "y", "submitted", job="900_0"),
        task("p/arm=x/s/c", status="submitted", job="900_1"),
        task("p/arm=y/s/c", "y", "submitted", job="900_3"),
        task("p/arm=x/s/d", status="submitted", job="900_4"),
        task("p/arm=y/s/d", "y", "done", exit_code=0),
        task("p/arm=x/s/e", status="failed", exit_code=2),
        task("p/arm=y/s/e", "y", "submitted", job="900_5"),
    ]
    snap = refresh(
        tmp_path,
        monkeypatch,
        tasks,
        outcomes={"p/arm=y/s/e": {"exit_code": -9, "signal": 9, "host": "gpu-02.x.org"}},
        squeue=SQUEUE,
        sacct="900_3|OUT_OF_MEMORY|gpu-07|00:10:00|0:125\n",
        running={"p/arm=x/s/b": (NOW - timedelta(seconds=75)).isoformat()},
    )
    got = {v.id: (v.state, v.detail) for v in snap.tasks}
    assert got == {
        "p/arm=x/s/a": ("pending", ""),
        "p/arm=y/s/a": ("interrupted", "exit -15"),
        "p/arm=x/s/b": ("running", "local"),
        "p/arm=y/s/b": ("running", ""),
        "p/arm=x/s/c": ("queued", "Priority"),
        "p/arm=y/s/c": ("missing", "oom"),
        "p/arm=x/s/d": ("missing", "unknown"),
        "p/arm=y/s/d": ("done", ""),
        "p/arm=x/s/e": ("failed", "exit 2"),
        "p/arm=y/s/e": ("killed", "signal 9"),
    }
    assert view(snap, "p/arm=x/s/b").elapsed == "00:01:15"
    assert view(snap, "p/arm=y/s/e").node == "gpu-02"
    assert snap.missing == {"oom": 1, "unknown": 1}
    # The task running locally is no longer in the backlog.
    assert snap.backlog == Backlog(not_submitted=2, quota=1000, in_use=4)
    assert snap.started


def test_without_slurm_a_submitted_task_says_only_that(tmp_path, monkeypatch):
    snap = refresh(tmp_path, monkeypatch, [task("p/arm=x/s/a", status="submitted", job="1_0")])
    assert snap.tasks[0].state == "submitted"
    assert snap.backlog is None


def test_arm_progress_imbalance_and_colocation(tmp_path, monkeypatch):
    tasks = []
    outcomes: dict[str, Any] = {}
    for i in range(10):
        for arm in ("x", "y"):
            tid = f"p/arm={arm}/s/i{i}"
            # arm x is all done; arm y only half
            done = arm == "x" or i < 5
            tasks.append(task(tid, arm, "done" if done else "pending", exit_code=0))
            if done:
                outcomes[tid] = {
                    "exit_code": 0,
                    "signal": None,
                    "host": f"n{i % 3 if arm == 'x' else 0}",
                }
    snap = refresh(tmp_path, monkeypatch, tasks, outcomes=outcomes)
    assert [(str(a.arm), a.finished, a.total) for a in snap.arms] == [
        ("p/arm=x", 10, 10),
        ("p/arm=y", 5, 10),
    ]
    assert snap.imbalanced
    assert {str(a) for a in text.behind(snap)} == {"p/arm=y"}
    # inputs 0..4 have both arms on a node; x ran on n{i%3}, y on n0: same for i=0, 3
    assert snap.colocation == Colocation(same=2, complete=5)
    assert snap.inputs == 10


class FakeSlurm:
    """squeue/sacct/sacctmgr from recorded text; counts what was asked."""

    def __init__(self, squeue: str = "", sacct: str = "") -> None:
        self.squeue, self.sacct = squeue, sacct
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        out = {"squeue": self.squeue, "sacct": self.sacct, "sacctmgr": "\n1000\n"}[argv[0]]
        return subprocess.CompletedProcess(argv, 0, out, "")

    def count(self, cmd: str) -> int:
        return sum(1 for a in self.calls if a[0] == cmd)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def write_campaign(tmp_path: Path, tasks: list[dict]) -> Path:
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps({"tasks": tasks}))
    return path


def refresh(
    tmp_path: Path,
    monkeypatch,
    tasks: list[dict],
    *,
    outcomes: dict[str, dict] | None = None,
    squeue: str | None = None,
    sacct: str = "",
    running: dict[str, str] | None = None,
) -> Snapshot:
    """One `Poller.refresh` over `tasks`, with `outcomes` written as each task's
    ``outcome.json``, `running` as a local run's ``running.json``, and Slurm's
    answers recorded (``squeue=None``: Slurm is not asked)."""
    for t in tasks:
        run_dir = tmp_path / "runs" / t["id"]
        run_dir.mkdir(parents=True)
        t["run_dir"] = str(run_dir)
        if outcomes and t["id"] in outcomes:
            (run_dir / "outcome.json").write_text(json.dumps(outcomes[t["id"]]))
    path = write_campaign(tmp_path, tasks)
    if running is not None:
        local.running_path(path).write_text(
            json.dumps({"host": socket.gethostname(), "pid": os.getpid(), "running": running})
        )
    monkeypatch.setattr(scut_clock, "now", lambda: NOW)
    fake = FakeSlurm(squeue=squeue or "", sacct=sacct)
    return Poller(path, slurm=squeue is not None, runner=fake).refresh()


def test_poller_asks_squeue_once_per_refresh_and_never_too_often(tmp_path):
    path = write_campaign(
        tmp_path, [task(f"p/arm=x/s/i{i}", status="submitted", job=f"900_{i}") for i in range(50)]
    )
    rows = "\n".join(f"900_{i}|PENDING|Priority||0:00" for i in range(50))
    fake, clock = FakeSlurm(squeue=rows), Clock()
    poller = Poller(path, slurm=True, runner=fake, monotonic=clock)
    snaps = [poller.refresh() for _ in range(5)]
    assert fake.count("squeue") == 1, "refreshing faster than the floor must reuse the answer"
    assert snaps[-1].effective == {"queued": 50}
    clock.t = MIN_INTERVAL
    poller.refresh()
    assert fake.count("squeue") == 2
    assert fake.count("sacctmgr") == 1, "the quota is read once per session"
    assert fake.count("sacct") == 0, "nothing is missing"


def test_poller_asks_sacct_once_for_newly_missing_tasks(tmp_path):
    tasks = [task(f"p/arm=x/s/i{i}", status="submitted", job=f"900_{i}") for i in range(20)]
    path = write_campaign(tmp_path, tasks)
    acct = "\n".join(f"900_{i}|TIMEOUT|gpu-01|02:00:00|0:15" for i in range(10))
    # 10 are still queued; the other 10 have gone missing
    queue = "\n".join(f"900_{i}|PENDING|Priority||0:00" for i in range(10, 20))
    fake, clock = FakeSlurm(squeue=queue, sacct=acct), Clock()
    poller = Poller(path, slurm=True, runner=fake, monotonic=clock)
    snap = poller.refresh()
    assert fake.count("sacct") == 1, "one batched call, never one per task"
    sacct_argv = next(a for a in fake.calls if a[0] == "sacct")
    assert sacct_argv[2] == ",".join(sorted(f"900_{i}" for i in range(10)))
    assert snap.missing == {"timeout": 10}

    clock.t += MIN_INTERVAL
    poller.refresh()
    assert fake.count("sacct") == 1, "terminal rows are kept for the session"


def test_poller_reads_a_settled_outcome_once(tmp_path, monkeypatch):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    path = write_campaign(
        tmp_path, [task("p/arm=x/s/a", status="done", exit_code=0, run_dir=str(run_dir))]
    )
    (run_dir / "outcome.json").write_text(
        json.dumps({"exit_code": 0, "signal": None, "host": "n1"})
    )
    reads = []
    from scut import products

    real = products.read_outcome

    def counted(run_dir):
        reads.append(run_dir)
        return real(run_dir)

    monkeypatch.setattr(products, "read_outcome", counted)
    poller = Poller(path, slurm=False)
    snaps = [poller.refresh() for _ in range(3)]
    assert len(reads) == 1
    assert snaps[-1].tasks[0].node == "n1"


def write_summary_for(path: Path, tasks: list[dict], outcomes: dict[str, dict | None]) -> None:
    """``postprocess/1/summary.json`` as the hook writes it: each task's job and outcome."""
    from scut import postprocess

    entries = {
        t["id"]: postprocess.SummaryEntry(t["slurm_job_id"], outcomes.get(t["id"]))
        for t in tasks
        if t["id"] in outcomes
    }
    summary = postprocess.Summary(1, "2026-12-01T00:00:00+00:00", entries)
    (path.parent / "postprocess" / "1").mkdir(parents=True)
    postprocess.write_summary(path, summary)


def poll_counting_reads(path: Path, monkeypatch) -> tuple[Snapshot, list[str], Poller]:
    from scut import products

    reads: list[str] = []
    real = products.read_outcome

    def counted(run_dir):
        reads.append(run_dir)
        return real(run_dir)

    monkeypatch.setattr(products, "read_outcome", counted)
    poller = Poller(path, slurm=False)
    return poller.refresh(), reads, poller


def test_a_finished_campaign_is_shown_from_its_summary_without_reading_run_dirs(
    tmp_path, monkeypatch
):
    """Two reads (the directory and the file) instead of one per task."""
    tasks = [
        task(f"p/arm=x/s/i{i}", status="submitted", job=f"900_{i}", run_dir=str(tmp_path / f"r{i}"))
        for i in range(30)
    ]  # the run dirs are not even there
    path = write_campaign(tmp_path, tasks)
    ok = {"exit_code": 0, "signal": None, "host": "n1.cluster"}
    write_summary_for(path, tasks, {t["id"]: ok for t in tasks})
    snap, reads, poller = poll_counting_reads(path, monkeypatch)
    assert reads == []
    assert poller.summarised == 30
    assert snap.effective == {"done": 30}
    assert {v.node for v in snap.tasks} == {"n1"}


def test_what_the_summary_lacks_is_read_from_the_run_dir(tmp_path, monkeypatch):
    """A null in the summary says "no file then"; one may have appeared since.  The
    same goes for a task the summary has no entry for (added by an extension)."""
    tasks = [
        task("p/arm=x/s/a", status="submitted", job="900_0", run_dir=str(tmp_path / "a")),
        task("p/arm=x/s/b", status="submitted", job="900_1", run_dir=str(tmp_path / "b")),
        task("p/arm=x/s/c", status="submitted", job="900_2", run_dir=str(tmp_path / "c")),
    ]
    for name in "abc":
        (tmp_path / name).mkdir()
    ok = {"exit_code": 0, "signal": None, "host": "n1"}
    path = write_campaign(tmp_path, tasks)
    write_summary_for(path, tasks[:2], {"p/arm=x/s/a": ok, "p/arm=x/s/b": None})
    (tmp_path / "b" / "outcome.json").write_text(json.dumps({**ok, "exit_code": 3}))
    (tmp_path / "c" / "outcome.json").write_text(json.dumps(ok))
    snap, reads, _ = poll_counting_reads(path, monkeypatch)
    assert sorted(reads) == [str(tmp_path / "b"), str(tmp_path / "c")]
    assert {v.id: v.state for v in snap.tasks} == {
        "p/arm=x/s/a": "done",
        "p/arm=x/s/b": "failed",
        "p/arm=x/s/c": "done",
    }


def test_a_summary_is_not_taken_for_a_task_that_was_run_again(tmp_path, monkeypatch):
    """The entry is for the Slurm job it was written for; a resubmitted task has a new one."""
    run = tmp_path / "run"
    run.mkdir()
    old = task("p/arm=x/s/a", status="submitted", job="900_0", run_dir=str(run))
    path = write_campaign(tmp_path, [{**old, "slurm_job_id": "950_0"}])
    write_summary_for(path, [old], {old["id"]: {"exit_code": 0, "signal": None}})
    (run / "outcome.json").write_text(json.dumps({"exit_code": 1, "signal": None}))
    snap, reads, poller = poll_counting_reads(path, monkeypatch)
    assert reads == [str(run)]
    assert poller.summarised == 0
    assert snap.tasks[0].state == "failed"


def test_a_halted_outcome_in_the_summary_is_not_trusted(tmp_path, monkeypatch):
    """A halted campaign gets its summary too, and its tasks run again once resumed,
    in a local run with no job id to tell the two runs apart."""
    run = tmp_path / "run"
    run.mkdir()
    t = task("p/arm=x/s/a", status="done", exit_code=0, run_dir=str(run))
    path = write_campaign(tmp_path, [t])
    write_summary_for(path, [t], {t["id"]: {"exit_code": None, "halted": True}})
    (run / "outcome.json").write_text(json.dumps({"exit_code": 0, "signal": None, "host": "n2"}))
    snap, reads, _ = poll_counting_reads(path, monkeypatch)
    assert reads == [str(run)]
    assert snap.tasks[0].node == "n2"


def test_a_campaign_without_a_summary_is_read_as_before(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    t = task("p/arm=x/s/a", status="done", exit_code=0, run_dir=str(run))
    path = write_campaign(tmp_path, [t])
    (run / "outcome.json").write_text(json.dumps({"exit_code": 0, "signal": None}))
    _, reads, poller = poll_counting_reads(path, monkeypatch)
    assert reads == [str(run)]
    assert poller.summarised == 0


def test_the_summary_is_looked_for_once_per_session(tmp_path, monkeypatch):
    from scut import postprocess

    t = task("p/arm=x/s/a", status="pending")
    path = write_campaign(tmp_path, [t])
    looked: list[Path] = []
    real = postprocess.newest_summary

    def spy(tasks_path: Path):
        looked.append(tasks_path)
        return real(tasks_path)

    monkeypatch.setattr(postprocess, "newest_summary", spy)
    poller = Poller(path, slurm=False)
    for _ in range(3):
        poller.refresh()
    assert len(looked) == 1


def test_an_aborted_task_is_aborted_not_missing_and_its_run_dir_is_not_read(tmp_path, monkeypatch):
    """`scut abort` moves what had not finished to ``aborted``: it must not look like
    a task Slurm lost (``missing``), nor cost a read of a run dir that holds a killed run."""
    tasks = [
        task("p/arm=x/s/a", status="aborted", job="900_0"),
        task("p/arm=x/s/b", status="aborted"),
        task("p/arm=x/s/c", status="failed", exit_code=2),
    ]
    path = write_campaign(tmp_path, tasks)
    snap, reads, _ = poll_counting_reads(path, monkeypatch)
    assert {v.id: v.state for v in snap.tasks} == {
        "p/arm=x/s/a": "aborted",
        "p/arm=x/s/b": "aborted",
        "p/arm=x/s/c": "failed",
    }
    assert snap.effective == {"aborted": 2, "failed": 1}
    assert reads == ["/nonexistent/p/arm=x/s/c"]
    line = text.arm_line(snap.arms[0], 10)
    assert "aborted 2" in line
    assert "left" not in line


def test_a_task_ending_during_a_refresh_is_done_not_missing(tmp_path):
    """The task ends between ``squeue`` and the read of its outcome: squeue no
    longer lists it, and its ``outcome.json`` is there.  Read in the other
    order, neither showed it and it was ``missing`` until the next refresh."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    path = write_campaign(
        tmp_path, [task("p/arm=x/s/a", status="submitted", job="900_0", run_dir=str(run_dir))]
    )

    def ends_now(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[0] == "squeue":
            (run_dir / "outcome.json").write_text(json.dumps({"exit_code": 0, "signal": None}))
        return FakeSlurm()(argv)

    snap = Poller(path, slurm=True, runner=ends_now).refresh()
    assert snap.tasks[0].state == "done"


def partial_campaign(tmp_path: Path, n: int, monkeypatch) -> tuple[Path, Clock]:
    """`n` submitted tasks whose outcomes are all there; each read takes 100 s
    on the returned clock, so every read is followed by a partial snapshot.

    Read with ``readers=1``: the clock moves inside the read, so reads on
    other threads would move it at moments the test cannot fix."""
    from scut import products

    tasks = []
    for i in range(n):
        run_dir = tmp_path / f"run{i}"
        run_dir.mkdir()
        (run_dir / "outcome.json").write_text(json.dumps({"exit_code": 0, "signal": None}))
        tasks.append(
            task(f"p/arm=x/s/i{i}", status="submitted", job=f"9_{i}", run_dir=str(run_dir))
        )
    clock = Clock()
    real = products.read_outcome

    def slow(run_dir):
        clock.t += 100
        return real(run_dir)

    monkeypatch.setattr(products, "read_outcome", slow)
    return write_campaign(tmp_path, tasks), clock


def test_poller_reports_partial_snapshots_from_the_top(tmp_path, monkeypatch):
    path, clock = partial_campaign(tmp_path, 4, monkeypatch)
    partials: list[Snapshot] = []
    final = Poller(path, slurm=False, monotonic=clock, readers=1).refresh(partials.append)
    assert [p.loading for p in partials] == [Loading(n, 4) for n in range(4)]
    for n, p in enumerate(partials):
        assert [v.state for v in p.tasks] == ["done"] * n + ["reading"] * (4 - n)
    assert final.loading is None
    assert final.effective == {"done": 4}


def test_poller_spaces_partial_snapshots_out(tmp_path, monkeypatch):
    path, clock = partial_campaign(tmp_path, 4, monkeypatch)
    real = views.task_view

    def slow_view(*args, **kwargs):
        clock.t += 12.5  # 4 tasks: a partial snapshot costs half a read
        return real(*args, **kwargs)

    monkeypatch.setattr(views, "task_view", slow_view)
    partials: list[Snapshot] = []
    Poller(path, slurm=False, monotonic=clock, readers=1).refresh(partials.append)
    # After the one at 1 read, the next is due 9 x 50 s later: not before the end.
    assert [p.loading.read for p in partials if p.loading] == [0, 1]


def test_poller_without_progress_reports_nothing_partial(tmp_path, monkeypatch):
    path, clock = partial_campaign(tmp_path, 3, monkeypatch)
    snap = Poller(path, slurm=False, monotonic=clock, readers=1).refresh()
    assert snap.loading is None
    assert snap.effective == {"done": 3}


def outcome_campaign(tmp_path: Path, n: int) -> Path:
    """`n` submitted tasks; task i's ``outcome.json`` says it ran on ``n<i>``."""
    tasks = []
    for i in range(n):
        run_dir = tmp_path / f"run{i}"
        run_dir.mkdir()
        (run_dir / "outcome.json").write_text(
            json.dumps({"exit_code": 0, "signal": None, "host": f"n{i}"})
        )
        tasks.append(
            task(f"p/arm=x/s/i{i}", status="submitted", job=f"9_{i}", run_dir=str(run_dir))
        )
    return write_campaign(tmp_path, tasks)


def test_outcomes_are_read_several_at_a_time(tmp_path, monkeypatch):
    """On a cluster filesystem a read is mostly a wait for the metadata server,
    so they overlap: here no read can end until four are under way at once."""
    from scut import products

    path = outcome_campaign(tmp_path, 8)
    together = threading.Barrier(4, timeout=10)
    real = products.read_outcome

    def overlapping(run_dir):
        together.wait()  # BrokenBarrierError, after 10 s, if reads come one by one
        return real(run_dir)

    monkeypatch.setattr(products, "read_outcome", overlapping)
    snap = Poller(path, slurm=False, readers=4).refresh()
    assert snap.effective == {"done": 8}


def test_outcomes_read_out_of_order_are_kept_in_task_order(tmp_path, monkeypatch):
    """The last task's read ends first; each partial snapshot is still the top
    of the table, and every outcome lands on its own task."""
    from scut import products

    n = 4
    path = outcome_campaign(tmp_path, n)
    ended = {str(tmp_path / f"run{i}"): threading.Event() for i in range(n)}
    real = products.read_outcome

    def backwards(run_dir):
        i = int(Path(run_dir).name.removeprefix("run"))
        if i + 1 < n:
            assert ended[str(tmp_path / f"run{i + 1}")].wait(10)
        found = real(run_dir)
        ended[str(run_dir)].set()
        return found

    monkeypatch.setattr(products, "read_outcome", backwards)
    ticks = iter(range(0, 10**6, 100))  # every step is due: a partial after each read
    partials: list[Snapshot] = []
    final = Poller(path, slurm=False, readers=n, monotonic=lambda: next(ticks)).refresh(
        partials.append
    )
    for p in partials:
        assert p.loading is not None
        k = p.loading.read
        assert [v.state for v in p.tasks] == ["done"] * k + ["reading"] * (n - k)
    assert [v.node for v in final.tasks] == [f"n{i}" for i in range(n)]


def test_a_dropped_reader_waits_only_for_the_reads_it_handed_out(monkeypatch):
    """Ctrl-C under ``--watch``, or the viewer quitting, half way through a large
    campaign: only the few reads already handed to the threads are made, not
    the thousands still to go (Python lets a pool finish its queue at exit)."""
    from scut import products

    reads: list[str] = []
    monkeypatch.setattr(products, "read_outcome", reads.append)  # returns None: no file
    tasks = [task(f"p/arm=x/s/i{i}", status="submitted", job=f"9_{i}") for i in range(1000)]
    ticks = iter(range(0, 10**6, 100))
    reader = OutcomeReader(tasks, OutcomeCache(), lambda: next(ticks), readers=2)
    steps = iter(reader)
    assert next(steps) == Loading(0, 1000)
    assert next(steps) == Loading(1, 1000)
    steps.close()
    # Four handed out at the start, one more for the one taken.
    assert len(reads) <= 5


def test_summary_of_a_partial_snapshot_is_its_progress_only(tmp_path, monkeypatch):
    path, clock = partial_campaign(tmp_path, 4, monkeypatch)
    partials: list[Snapshot] = []
    Poller(path, slurm=False, monotonic=clock, readers=1).refresh(partials.append)
    lines = text.summary(partials[2])
    assert lines[0].startswith("4 tasks")
    assert lines[1].startswith("reading outcome.json: 2 / 4 ")
    assert "50%" in lines[1]
    assert len(lines) == 2, "no counts and no arms over half the outcomes"


def test_poller_unavailable_slurm_is_said_not_hidden(tmp_path):
    path = write_campaign(tmp_path, [task("p/arm=x/s/a", status="submitted", job="1_0")])

    def broken(argv):
        raise FileNotFoundError(argv[0])

    snap = Poller(path, slurm=True, runner=broken).refresh()
    assert snap.slurm.startswith("unavailable")
    assert snap.tasks[0].state == "submitted"
    assert "Slurm: unavailable" in text.backlog_line(snap)


def test_read_running_ignores_a_dead_run(tmp_path):
    path = tmp_path / "tasks.json"
    rec = {"pid": os.getpid(), "host": socket.gethostname(), "running": {"a": "t"}}
    local.running_path(path).write_text(json.dumps(rec))
    assert poller_module.read_running(path) == {"a": "t"}
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    local.running_path(path).write_text(json.dumps({**rec, "pid": dead.pid}))
    assert poller_module.read_running(path) == {}


def test_a_local_run_leaves_no_running_file(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.2)
    local.run_local(tasks_path, jobs=2)
    assert not local.running_path(tasks_path).exists()
    assert {t["status"] for t in tasks_of(tasks_path)} == {"done", "failed"}
    # The wrapper now says where and when it ran.
    snap = Poller(tasks_path, slurm=False).refresh()
    assert all(v.node and v.elapsed for v in snap.tasks)


def test_status_json_keeps_its_keys_and_adds_the_snapshot(tmp_path, capsys):
    tasks_path = build_sleeper(tmp_path)
    capsys.readouterr()
    assert cli.main(["status", str(tasks_path), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert list(out)[:4] == ["tasks_path", "total", "counts", "produced"]
    assert out["counts"] == {"pending": 4}
    assert out["effective"] == {"pending": 4}
    assert [a["arm"] for a in out["arms"]] == ["sleep/arm=x", "sleep/arm=y"]
    assert out["slurm"] == "off"


def test_status_watch_needs_no_textual(tmp_path):
    """`--watch` is the fallback for installs without the tui extra; and plain
    commands must not import Textual at all (startup time)."""
    tasks_path = build_sleeper(tmp_path)
    code = (
        "import sys\n"
        "from scut.snapshot.poller import Poller\n"
        "from scut.tui import text\n"
        "from scut import cli\n"
        f"p = Poller(__import__('pathlib').Path({str(tasks_path)!r}), slurm=False)\n"
        "text.watch(p, 60, out=sys.stdout, clear=False, rounds=1)\n"
        "cli.build_argparser()\n"
        "assert 'textual' not in sys.modules, 'textual imported'\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert "pending 4" in done.stdout


def test_watch_redraws_until_interrupted(tmp_path):
    import io

    path = write_campaign(tmp_path, [task("p/arm=x/s/a")])
    out = io.StringIO()
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    assert text.watch(Poller(path, slurm=False), 60, out=out, clear=True, sleep=sleep) == 0
    assert out.getvalue().count(text.CLEAR) == 2
    assert sleeps == [60, 60]


def test_view_without_textual_refuses_and_points_to_watch(tmp_path, monkeypatch, capsys):
    tasks_path = build_sleeper(tmp_path)
    monkeypatch.setitem(sys.modules, "scut.tui.app", None)
    assert cli.main(["view", str(tasks_path)]) == 1
    assert "status --watch" in capsys.readouterr().err


def test_interval_has_a_floor():
    args = cli.build_argparser().parse_args(["status", "--watch", "--interval", "5"])
    assert cli._interval(args) == MIN_INTERVAL


@pytest.mark.parametrize(
    ("query", "state", "ids"),
    [
        ("", "all", ["p/arm=x/s/a", "p/arm=y/s/a", "p/arm=x/t/b"]),
        ("arm=p/arm=y", "all", ["p/arm=y/s/a"]),
        ("set=t", "all", ["p/arm=x/t/b"]),
        ("s/a", "all", ["p/arm=x/s/a", "p/arm=y/s/a"]),
        ("", "failed", ["p/arm=y/s/a", "p/arm=x/t/b"]),
        ("arm=*x", "failed", ["p/arm=x/t/b"]),
    ],
)
def test_filters(tmp_path, monkeypatch, query, state, ids):
    snap = refresh(
        tmp_path,
        monkeypatch,
        [
            task("p/arm=x/s/a", status="done", exit_code=0),
            task("p/arm=y/s/a", "y", "failed", exit_code=1),
            task("p/arm=x/t/b", status="failed", exit_code=1, killed_by=9),
        ],
    )
    q = TaskSelection.parse(query, state)
    assert [v.id for v in snap.tasks if q(v)] == ids


def test_every_column_that_names_a_task_is_a_filter_key():
    view = TaskView(0, "solve/seed=1+set=a/hard/i1", Arm("solve", (("seed", "1"), ("set", "a"))),
                    "hard/i1", "done")  # fmt: skip
    columns = details.IdentityColumns.of([view])
    factors = columns.factors
    # By position, not by name: a factor "set" gives the table two "set" columns.
    keys = ["program", *(f"factor.{f}" for f in factors), "set", "run"]
    assert len(keys) == len(columns.headers)
    for key, cell in zip(keys, columns.cells(view), strict=True):
        selection = TaskSelection.parse(f"{key}={cell}", factors=factors)
        assert not selection.unknown
        assert selection(view), key
    # A factor called like a built-in key: the key keeps its meaning.
    assert TaskSelection.parse("set=hard", factors=factors)(view)
    assert not TaskSelection.parse("set=a", factors=factors)(view)
    assert TaskSelection.parse("seed=1", factors=factors)(view)
    assert not TaskSelection.parse("seed=2", factors=factors)(view)


@pytest.mark.parametrize(
    ("text", "states", "hinted"),
    [
        ("state=failed", {"failed"}, True),
        ("state=killed", {"killed"}, True),
        ("state=failed|killed", {"failed", "killed"}, False),
        ("state=done", {"done"}, False),
    ],
)
def test_state_filters_are_exact_and_say_what_they_leave_out(text, states, hinted):
    selection = TaskSelection.parse(text)
    views = [TaskView(0, "p/s/i", Arm("p"), "s/i", s) for s in ("failed", "killed", "done")]
    assert {v.state for v in views if selection(v)} == states
    assert (selection.hint is not None) == hinted


def test_unknown_filter_keys_are_reported():
    assert TaskSelection.parse("color=red x").unknown == ("color",)


def _details_of(tasks_path: Path, index: int, **changes: Any) -> details.TaskDetails:
    data = json.loads(tasks_path.read_text())
    data.update(changes.pop("data", {}))
    t = data["tasks"][index]
    t.update(changes)
    view = TaskView(index=index, id=t["id"], arm=Arm(""), input="", state="failed")
    return details.details(t, view, data, tasks_path)


def test_details_of_a_failed_run(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    d = _details_of(tasks_path, 3)  # b.json, arm y: the one that fails
    assert d.factors == (details.FactorLevel("arm", "y"),)
    assert d.argv[d.argv.index("--") + 1 :][:2] == ("python3", "-u")
    assert d.outcome is not None
    assert d.outcome[0] == details.Fact("exit code", "1", bad=True)
    # `dependencies` (the hashes the run was checked against) are rows of their
    # own, not a fact: they say the same in every healthy run.
    assert [f.label for f in d.outcome] == ["exit code", "started", "finished", "host", "produced"]
    assert [(dep.name, dep.changed) for dep in d.dependencies] == [("scut-wrapper", False)]
    assert [log.name for log in d.logs] == ["stderr", "stdout"]
    start = next(e for e in d.events if e.type == "start")
    assert start.at is not None
    assert details.Fact("arm", "y") in start.fields
    assert all(f.label != "_ts_us" for e in d.events for f in e.fields)


def test_details_before_a_run_and_a_table_factor_s_tokens(tmp_path):
    tasks_path = build_sleeper(tmp_path)
    d = _details_of(tasks_path, 1, data={"level_tokens": {"arm": {"y": ["--fast", "-k", "3"]}}})
    assert d.factors == (details.FactorLevel("arm", "y", ("--fast", "-k", "3")),)
    assert (d.outcome, d.dependencies, d.logs, d.events_file, d.events) == (None, (), (), None, ())


def test_details_turn_an_outcome_into_facts(tmp_path):
    tasks_path = build_sleeper(tmp_path)
    run_dir = tmp_path / "run"
    (run_dir / "events").mkdir(parents=True)
    outcome = {
        "exit_code": -15,
        "signal": 15,
        "started_at_us": 1_799_999_999_000_000,
        "program_started_at_us": 1_800_000_000_000_000,
        "program_exited_at_us": 1_800_000_075_000_000,
        "finished_at_us": 1_800_000_076_000_000,
        "host": "n1",
        "products": {"a.csv": {"size": 10, "sha256": "x"}, "b.csv": None},
        "produced": False,
        "added_later": [1],
    }
    (run_dir / "outcome.json").write_text(json.dumps(outcome))
    d = _details_of(tasks_path, 0, run_dir=str(run_dir))
    assert d.outcome is not None
    got = {f.label: (f.value, f.bad) for f in d.outcome}
    assert got["exit code"] == ("-15", True)
    assert got["killed by"] == ("signal 15 (SIGTERM)", True)
    assert got["finished"][0].endswith("(0:01:15)")
    assert got["produced"] == ("no", True)
    assert got["  a.csv"] == ("10 bytes", False)
    assert got["  b.csv"] == ("missing", True)
    assert got["added_later"] == ("[1]", False), "a field this scut does not know is still shown"


@pytest.mark.parametrize(("seconds", "shown"), [(0.14, "0.1 s"), (42.4, "42 s"), (3723, "1:02:03")])
def test_duration(seconds, shown):
    assert details.duration(seconds) == shown


def test_help_imports_neither_the_snapshot_nor_textual():
    """`scut --help` must not get slower for the viewer: both load only when used."""
    code = (
        "import sys\n"
        "from scut import cli\n"
        "cli.build_argparser()\n"
        "loaded = [m for m in ('scut.snapshot', 'textual') if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_outcome_cache_tells_a_miss_from_a_hit_with_nothing():
    from scut.snapshot.outcomes import Hit, Miss

    cache = OutcomeCache()
    settled = task("p/arm=x/s/a", status="done", job="1_0")
    waiting = task("p/arm=x/s/b", status="submitted", job="1_1")
    assert cache.lookup(settled) == Miss()
    cache.remember(settled, None)
    assert cache.lookup(settled) == Hit(None), "a settled task with no file is not asked again"
    cache.remember(waiting, None)
    assert cache.lookup(waiting) == Miss(), "a submitted task may still get its file"
    cache.remember(waiting, {"exit_code": 0})
    assert cache.lookup(waiting) == Hit({"exit_code": 0})
    resubmitted = task("p/arm=x/s/b", status="submitted", job="2_1")
    assert cache.lookup(resubmitted) == Miss(), "a new job id is read afresh"


def test_arm_is_built_from_the_factors_and_described_as_key_values():
    # A level may contain the separators, which is why the text is never taken apart again.
    arm = Arm.of(cast("Any", {"program": "solve", "factors": {"seed": 1, "cmd": "a=b+c/d"}}))
    assert arm.levels == (("seed", "1"), ("cmd", "a=b+c/d"))
    assert str(arm) == "solve/seed=1+cmd=a=b+c/d"  # the text task ids and --json use
    assert arm.describe() == "solve  seed=1 cmd=a=b+c/d"
    bare = Arm.of(cast("Any", {"program": "solve", "factors": {}}))
    assert str(bare) == bare.describe() == "solve"


def test_a_task_is_named_in_columns_one_per_part_of_its_id():
    def v(program: str, levels: tuple[tuple[str, str], ...], input_: str) -> TaskView:
        return TaskView(index=0, id="", arm=Arm(program, levels), input=input_, state="done")

    a = v("solve", (("seed", "1"), ("cmd", "a=b")), "hard/j30/j3010_1")
    b = v("solve", (("seed", "2"), ("cmd", "a=b"), ("new", "x")), "easy/i1")  # an arm added later
    assert (a.input_set, a.run_name) == ("hard", "j30/j3010_1")  # the run name is a path
    columns = details.IdentityColumns.of([a, b])
    assert columns.factors == ("seed", "cmd", "new")
    assert columns.headers == ("program", "seed", "cmd", "new", "set", "run")
    assert columns.cells(a) == ("solve", "1", "a=b", "", "hard", "j30/j3010_1")
    assert columns.cells(b) == ("solve", "2", "a=b", "x", "easy", "i1")


# A halted run leaves an outcome.json (exit_code None) that stays until the next
# submission's wrapper starts and clears it.  It must not show a resubmitted task
# as failed, nor, in `status`'s recorded totals, as pending.
HALTED_OUTCOME = {"exit_code": None, "signal": None, "halted": True, "produced": False}


def _resubmitted_view(queue: dict[str, QueueRow] | None) -> TaskView:
    return views.task_view(
        0,
        task("p/a", status="submitted", job="901_0"),
        outcome=HALTED_OUTCOME,
        queue=queue,
        acct={},
        local_running={},
        now=NOW,
    )


def test_resubmitted_task_with_a_halted_outcome_is_not_failed():
    running = _resubmitted_view({"901_0": QueueRow("RUNNING", "", "cpu-01", "0:10")})
    queued = _resubmitted_view({"901_0": QueueRow("PENDING", "Priority", "", "0:00")})
    assert (running.state, running.node) == ("running", "cpu-01")
    assert queued.state == "queued"


def test_halted_outcome_of_a_task_not_in_the_queue_is_pending_not_failed():
    queues: list[dict[str, QueueRow] | None] = [{}, None]
    for queue in queues:
        v = _resubmitted_view(queue)
        assert (v.state, v.detail) == ("pending", "halted")


def test_status_does_not_put_back_a_task_slurm_has_again(tmp_path):
    from scut import products

    (tmp_path / "outcome.json").write_text(json.dumps(HALTED_OUTCOME))
    data: Any = {"tasks": [task("p/a", status="submitted", job="901_0", run_dir=str(tmp_path))]}
    products.reconcile(data, in_flight={"p/a"})
    assert data["tasks"][0]["status"] == "submitted"
    products.reconcile(data)
    assert data["tasks"][0]["status"] == "pending"
