"""Archiving run directories (`scut.tui.archive`): what goes in, and what it refuses."""

from __future__ import annotations

import json
import os
import tarfile
from pathlib import Path

import pytest
from test_schedule import build_sleeper

from scut.config import ScutError
from scut.submit import local
from scut.tui import archive


def job_for(tasks_path: Path, only: str = "") -> archive.ArchiveJob:
    tasks = [t for t in json.loads(tasks_path.read_text())["tasks"] if only in t["id"]]
    return archive.ArchiveJob.for_tasks(tasks, tasks_path, "some tasks", "sleep/arm=x")


def names(path: Path) -> list[str]:
    with tarfile.open(path) as tar:
        return tar.getnames()


def test_the_archive_holds_the_selected_runs_and_tasks_json_rooted_at_the_campaign(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    campaign = tasks_path.parent.resolve().name
    seen: list[tuple[int, int]] = []

    result = archive.write(
        job_for(tasks_path, "arm=x"), tmp_path / "x.tgz", lambda d, t: seen.append((d, t))
    )

    got = names(tmp_path / "x.tgz")
    assert f"{campaign}/tasks.json" in got
    assert any(n.startswith(f"{campaign}/experiments/sleep/arm=x/cases/a") for n in got)
    assert not any("arm=y" in n for n in got), "only what was selected"
    assert result.members == len(got)
    assert result.size == (tmp_path / "x.tgz").stat().st_size
    assert seen[0][0] == 0
    assert seen[-1] == (result.members, result.members), "ends at 100%, with the true total"


def test_tasks_that_have_not_run_are_skipped_and_counted(tmp_path):
    tasks_path = build_sleeper(tmp_path)  # built, never run: no run directories
    result = archive.write(job_for(tasks_path), tmp_path / "all.tgz", lambda d, t: None)
    assert names(tmp_path / "all.tgz") == [f"{tasks_path.parent.resolve().name}/tasks.json"]
    assert result.not_run == 4


def test_an_existing_file_is_never_overwritten(tmp_path):
    tasks_path = build_sleeper(tmp_path)
    mine = tmp_path / "mine.tgz"
    mine.write_text("precious")
    with pytest.raises(ScutError, match="exists already"):
        archive.write(job_for(tasks_path), mine, lambda d, t: None)
    assert mine.read_text() == "precious"


def test_the_archive_may_not_be_written_inside_what_it_archives(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    run_dir = Path(json.loads(tasks_path.read_text())["tasks"][0]["run_dir"])
    with pytest.raises(ScutError, match="is being archived"):
        archive.write(job_for(tasks_path), run_dir / "self.tgz", lambda d, t: None)
    assert not (run_dir / "self.tgz").exists()


def test_a_cancelled_archive_leaves_nothing_behind(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    stop = []
    dest = tmp_path / "cancelled.tgz"

    def progress(done: int, total: int) -> None:
        stop.append(done)  # asked to stop once it has really started

    with pytest.raises(archive.Cancelled):
        archive.write(job_for(tasks_path), dest, progress, lambda: len(stop) > 0)
    assert not dest.exists()


def test_a_task_id_becomes_a_file_name():
    assert archive._file_safe("sleep/arm=x/cases/a") == "sleep_arm=x_cases_a"


@pytest.mark.parametrize(
    ("n", "shown"),
    [(0, "0 B"), (999, "999 B"), (1500, "1.5 kB"), (2_500_000, "2.5 MB"), (3e9, "3.0 GB")],
)
def test_sizes(n, shown):
    assert archive.human_size(n) == shown


def test_pickle_files_are_left_out_and_counted(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    run_dir = Path(json.loads(tasks_path.read_text())["tasks"][0]["run_dir"])
    (run_dir / "model.pkl").write_bytes(b"x")
    (run_dir / "events" / "SHAPE.PICKLE").write_bytes(b"x")  # any depth, any case
    (run_dir / "kept.txt").write_text("fine")
    seen: list[tuple[int, int]] = []

    result = archive.write(
        job_for(tasks_path), tmp_path / "p.tgz", lambda d, t: seen.append((d, t))
    )

    got = names(tmp_path / "p.tgz")
    assert not any(n.lower().endswith((".pkl", ".pickle")) for n in got)
    assert any(n.endswith("kept.txt") for n in got)
    assert result.pickles == 2
    assert seen[-1] == (result.members, result.members), "the total does not count them"


def test_the_default_directory_is_scratch_when_there_is_one_else_home(tmp_path, monkeypatch):
    monkeypatch.setattr("getpass.getuser", lambda: "me")
    assert archive.default_directory(tmp_path) == Path.home()  # no <root>/me yet
    (tmp_path / "me").mkdir()
    assert archive.default_directory(tmp_path) == tmp_path / "me"
    (tmp_path / "me").chmod(0o500)  # not ours to write: an archive there would fail
    try:
        if os.geteuid() != 0:  # root writes anywhere
            assert archive.default_directory(tmp_path) == Path.home()
    finally:
        (tmp_path / "me").chmod(0o700)


def test_a_path_in_a_git_repository_is_found(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "repo" / "deep" / "er").mkdir(parents=True)
    assert archive.git_root(tmp_path / "repo" / "deep" / "er") == (tmp_path / "repo").resolve()
    assert archive.git_root(tmp_path / "elsewhere") is None


@pytest.mark.parametrize(
    ("done", "total", "bar"),
    [(0, 10, "░" * 10), (5, 10, "█" * 5 + "░" * 5), (10, 10, "█" * 10), (0, 0, "█" * 10)],
)
def test_the_progress_bar_is_drawn_in_blocks(done, total, bar):
    assert archive.progress_bar(done, total, width=10) == bar
