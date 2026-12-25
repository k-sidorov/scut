"""``scut view`` under Textual's Pilot: no terminal, scripted key presses.

What the viewer must never do is part of what is tested: write ``tasks.json``
or touch its lock (taking it, even for a moment, could refuse a ``submit``).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_archive import names
from test_schedule import build_sleeper
from textual.binding import Binding
from textual.widgets import Button, Collapsible, DataTable, Input, Static

from scut import abort, archive, host
from scut.selection import STATE_FILTERS
from scut.snapshot.model import Snapshot
from scut.snapshot.poller import Poller
from scut.submit import local
from scut.tui import details
from scut.tui.app import ViewApp
from scut.tui.modals.abort import AbortScreen
from scut.tui.modals.archive import ArchiveScreen, progress_bar
from scut.tui.modals.command import CommandScreen
from scut.tui.modals.task import DetailsScreen


def run_app(tasks_path: Path, keys: list[str], check) -> None:
    async def main() -> None:
        app = ViewApp(tasks_path, slurm=False, interval=60)
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            for key in keys:
                await pilot.press(key)
                await pilot.pause()
            check(app)
            await pilot.press("escape", "q")

    asyncio.run(main())


def rows(app: ViewApp) -> list[str]:
    table = app.query_one("#tasks", DataTable)
    return [str(row.key.value) for row in table.ordered_rows]


def test_plan_mode_shows_every_task_and_the_command(tmp_path):
    tasks_path = build_sleeper(tmp_path)
    lock = tasks_path.with_name("tasks.json.lock")
    lock.unlink(missing_ok=True)
    before = tasks_path.stat().st_mtime_ns

    def check(app: ViewApp) -> None:
        assert app.plan_mode
        assert rows(app) == [t["id"] for t in json.loads(tasks_path.read_text())["tasks"]]
        preview = str(app.query_one("#preview", Static).render())
        assert "sleeper.py" in preview
        assert "--arm y" in preview  # the cursor moved to task 1

    run_app(tasks_path, ["down"], check)
    assert tasks_path.stat().st_mtime_ns == before
    assert not lock.exists(), "the viewer touched the lock"


def test_the_table_has_a_column_per_part_of_the_id(tmp_path):
    tasks_path = build_sleeper(tmp_path)

    def check_plan(app: ViewApp) -> None:
        table = app.query_one("#tasks", DataTable)
        assert [str(c.label) for c in table.ordered_columns] == [
            "program",
            "arm",  # the sleeper config's one factor
            "set",
            "run",
            "#",
        ]
        assert table.get_row_at(0)[:4] == ["sleep", "x", "cases", "a"]

    run_app(tasks_path, [], check_plan)

    local.run_local(tasks_path, jobs=2)

    def check_run(app: ViewApp) -> None:
        table = app.query_one("#tasks", DataTable)
        labels = [str(c.label) for c in table.ordered_columns]
        assert labels[:4] == ["program", "arm", "set", "run"]  # as in the plan
        assert labels[4:] == ["state", "node", "elapsed", "reason / exit"]

    run_app(tasks_path, [], check_run)


def test_the_nodes_tab_names_arms_as_status_does(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)

    def check(app: ViewApp) -> None:
        labels = [str(c.label) for c in app.query_one("#nodes", DataTable).ordered_columns]
        assert labels == ["node", "sleep  arm=x", "sleep  arm=y", "total"]

    run_app(tasks_path, [], check)


def test_run_mode_filter_and_details(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)

    def check_filter(app: ViewApp) -> None:
        assert not app.plan_mode
        assert rows(app) == ["sleep/arm=x/cases/a", "sleep/arm=x/cases/b"]

    run_app(tasks_path, ["slash", *"arm=*x", "enter"], check_filter)

    def check_failed(app: ViewApp) -> None:
        assert rows(app) == ["sleep/arm=y/cases/b"]
        screen = app.screen
        assert isinstance(screen, DetailsScreen)
        titles = [str(w.border_title) for w in screen.query(".section")]
        assert titles[0] == "command"
        assert titles[1].startswith("events · ")  # the program's account, before scut's
        assert titles[2:4] == ["outcome.json", "stderr · last 3 lines"]
        assert screen.shown.outcome is not None
        assert screen.shown.outcome[0].value == "1"
        # The wrapper checks itself: a dependency, in its table, collapsed.
        deps = screen.shown.dependencies
        assert [d.name for d in deps] == ["scut-wrapper"]
        assert not any(f.label == "dependencies" for f in screen.shown.outcome)
        assert screen.query_one(Collapsible).collapsed
        # `c` copied the command, as one line a shell can run.
        assert "sleeper.py --seconds 0.1 --arm y" in app.clipboard
        assert "\\" not in app.clipboard

    run_app(tasks_path, ["f", "enter", "c"], check_failed)


def test_dependencies_as_rows_with_the_changed_ones_marked():
    sha = {"a": "1" * 64, "b": "2" * 64, "c": "3" * 64}
    outcome = {
        "exit_code": None,
        "dependencies": {
            "a": {"path": "/x/a", "sha256": sha["a"]},
            "b": {"path": "/x/b", "sha256": sha["b"]},
        },
        "dependency_changed": [
            {"dependency": "b", "path": "/x/b", "expected": sha["b"], "found": None},
            # Not in `dependencies`: still listed, so a halt is never hidden.
            {"dependency": "c", "path": "/x/c", "expected": sha["c"], "found": "f" * 64},
        ],
    }
    assert details._dependencies(outcome) == (
        details.Dependency("a", "/x/a", sha["a"]),
        details.Dependency("b", "/x/b", sha["b"], found=None, changed=True),
        details.Dependency("c", "/x/c", sha["c"], found="f" * 64, changed=True),
    )
    facts = details._outcome(outcome)
    assert not any(f.label.startswith("dependenc") for f in facts)


def test_dependencies_open_only_when_one_changed():
    from scut.tui.modals.task import _dependencies

    same = details.Dependency("a", "/x/a", "1" * 64)
    assert _dependencies((same,)).collapsed
    assert not _dependencies(
        (same, details.Dependency("b", "/x/b", "2" * 64, changed=True))
    ).collapsed


def submitted_campaign(tmp_path: Path) -> Path:
    """Run the sleeper, then record its tasks as Slurm would leave them:
    ``submitted``, with only their ``outcome.json`` to say how they ended."""
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    data = json.loads(tasks_path.read_text())
    for i, t in enumerate(data["tasks"]):
        t["status"], t["slurm_job_id"] = "submitted", f"9_{i}"
    tasks_path.write_text(json.dumps(data))
    return tasks_path


def states(app: ViewApp) -> list[str]:
    table = app.query_one("#tasks", DataTable)
    return [str(table.get_row_at(i)[4]) for i in range(table.row_count)]


def test_the_first_read_is_shown_as_it_goes_and_filled_in_place(tmp_path, monkeypatch):
    tasks_path = submitted_campaign(tmp_path)
    partials: list[Snapshot] = []
    Poller(tasks_path, slurm=False).refresh(partials.append)
    first = partials[0]
    assert first.loading is not None

    def check(app: ViewApp) -> None:
        final = app.snapshot
        assert final is not None
        assert final.loading is None
        app.snapshot = None  # as if the first read were still under way
        app._partial_timer.resume()
        app.show(first)
        assert states(app) == ["reading"] * 4
        summary = str(app.query_one("#summary", Static).render())
        assert "reading outcome.json: 0 / 4" in summary
        table = app.query_one("#tasks", DataTable)
        table.move_cursor(row=2)
        cleared = []
        real_clear = table.clear

        def counted_clear(**kw: bool) -> DataTable[Any]:
            cleared.append(kw)
            return real_clear(**kw)

        monkeypatch.setattr(table, "clear", counted_clear)
        app.show(final)
        assert states(app) == [v.state for v in final.tasks]
        assert "reading" not in states(app)
        assert cleared == [], "filled in place, not cleared and refilled"
        assert table.cursor_row == 2
        # A partial arriving late never covers a complete snapshot.
        app._partial = first
        app._draw_partial()
        assert app.snapshot is final

    run_app(tasks_path, [], check)


def test_no_second_read_while_one_is_under_way(tmp_path, monkeypatch):
    tasks_path = build_sleeper(tmp_path)

    def check(app: ViewApp) -> None:
        reads = []
        monkeypatch.setattr(app.poller, "refresh", lambda progress=None: reads.append(progress))
        app._reading = True
        app.refresh_snapshot()
        app.action_refresh()
        assert reads == []

    run_app(tasks_path, [], check)


def test_tmux_hint_only_when_tmux_will_not_forward(monkeypatch):
    import subprocess

    from scut.tui import clipboard

    def tmux_says(value: str, code: int = 0):
        return lambda argv, **_: subprocess.CompletedProcess(argv, code, stdout=value + "\n")

    monkeypatch.delenv("TMUX", raising=False)
    assert clipboard.tmux_hint() is None  # not in tmux: nothing to ask

    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
    monkeypatch.setattr(subprocess, "run", tmux_says("on"))
    assert clipboard.tmux_hint() is None
    monkeypatch.setattr(subprocess, "run", tmux_says("external"))
    assert "set-clipboard on" in (clipboard.tmux_hint() or "")
    monkeypatch.setattr(subprocess, "run", tmux_says("", code=1))
    assert clipboard.tmux_hint() is None  # cannot ask: no claim


# --- `A`: abort, which cannot be undone -------------------------------------


@pytest.fixture
def on_slurm(monkeypatch):
    """A Slurm machine, and no command ever started: the screens are what is tested."""
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    started: list[list[str]] = []

    def not_started(self: CommandScreen) -> int:
        started.append(self.argv)
        return 0

    monkeypatch.setattr(CommandScreen, "_piped", not_started)
    return started


def test_what_an_abort_does_is_counted_from_the_snapshot(tmp_path):
    tasks_path = submitted_campaign(tmp_path)
    data = json.loads(tasks_path.read_text())
    data["tasks"][0]["status"] = "pending"
    data["tasks"][1]["slurm_job_id"] = "9_1"  # Slurm not asked: submitted, no outcome
    tasks_path.write_text(json.dumps(data))
    for t in data["tasks"][1:2]:
        (Path(t["run_dir"]) / "outcome.json").unlink()
    effects = details.AbortEffects.of(Poller(tasks_path, slurm=False).refresh())
    assert effects == details.AbortEffects(in_slurm=1, not_submitted=1, missing=0, kept=2)
    assert effects.to_abort == 2


def test_the_abort_dialog_says_what_it_costs_and_needs_the_word(tmp_path, on_slurm):
    tasks_path = build_sleeper(tmp_path)  # four pending tasks

    def check(app: ViewApp) -> None:
        screen = app.screen
        assert isinstance(screen, AbortScreen)
        shown = str(screen.query_one("#effects", Static).render())
        assert "4 tasks  not submitted yet" in shown
        assert "0 tasks  finished" in shown
        assert "cannot be resumed" in shown
        assert "scut build" in shown
        go = screen.query_one("#go", Button)
        assert go.disabled
        assert on_slurm == [], "nothing runs before the word is typed"

    # Enter and `y` (typed into the reason) do not abort; neither does a near miss.
    run_app(tasks_path, ["A"], check)
    run_app(tasks_path, ["A", "y", "enter", "enter"], check)
    run_app(tasks_path, ["A", "enter", *"abor", "enter"], check)
    assert on_slurm == []


def test_escape_leaves_the_campaign_as_it_was(tmp_path, on_slurm):
    tasks_path = build_sleeper(tmp_path)

    def check(app: ViewApp) -> None:
        assert not isinstance(app.screen, AbortScreen)

    run_app(tasks_path, ["A", *"abort", "escape"], check)
    assert on_slurm == []


def test_typing_the_word_runs_scut_abort_with_the_reason(tmp_path, on_slurm):
    tasks_path = build_sleeper(tmp_path)

    def check(app: ViewApp) -> None:
        assert isinstance(app.screen, CommandScreen)

    keys = ["A", *"wrong seed", "enter", *"abort", "enter"]
    run_app(tasks_path, keys, check)
    assert on_slurm == [[*on_slurm[0][:3], "abort", str(tasks_path), "--reason", "wrong seed"]]
    assert on_slurm[0][1:3] == ["-m", "scut.cli"]


def test_the_command_in_the_dialog_follows_the_reason(tmp_path, on_slurm):
    tasks_path = build_sleeper(tmp_path)

    def check(app: ViewApp) -> None:
        shown = str(app.screen.query_one("#command", Static).render())
        assert shown.endswith(f"abort {tasks_path} --reason oops")

    run_app(tasks_path, ["A", *"oops"], check)


def test_a_finished_campaign_has_nothing_to_abort(tmp_path, on_slurm):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)

    def check(app: ViewApp) -> None:
        assert not isinstance(app.screen, AbortScreen)

    run_app(tasks_path, ["A"], check)


def test_without_slurm_abort_only_explains(tmp_path):
    """`scut abort` cancels Slurm jobs; the machine conftest pins has none."""
    tasks_path = build_sleeper(tmp_path)
    told: list[str] = []

    def check(app: ViewApp) -> None:
        assert not isinstance(app.screen, AbortScreen)
        app.notify = lambda message, **_kw: told.append(message)  # type: ignore[method-assign]
        app.action_abort()
        assert "no Slurm" in told[0]

    run_app(tasks_path, ["A"], check)


def aborted_campaign(tmp_path: Path) -> Path:
    """Four tasks, as `scut abort` leaves them: two ran, two were given up on."""
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    data = json.loads(tasks_path.read_text())
    for t in data["tasks"][2:]:
        t["status"] = "aborted"
    tasks_path.write_text(json.dumps(data))
    record = abort.AbortRecord("2026-12-05T10:00:00+00:00", "login1", "wrong seed", [], 2)
    abort.path(tasks_path).write_text(json.dumps(record.to_json()))
    return tasks_path


def test_an_aborted_campaign_is_shown_as_aborted_and_cannot_be_submitted(tmp_path, on_slurm):
    tasks_path = aborted_campaign(tmp_path)
    told: list[str] = []

    def check(app: ViewApp) -> None:
        summary = str(app.query_one("#summary", Static).render())
        assert "ABORTED: aborted at 2026-12-05T10:00:00+00:00 on login1: wrong seed" in summary
        assert "an aborted one is not resumed" in summary
        assert states(app).count("aborted") == 2
        app.notify = lambda message, **_kw: told.append(message)  # type: ignore[method-assign]
        app.action_submit_more()
        app.action_abort()
        assert "not resumed" in told[0]
        assert told[1].startswith("already aborted at")
        assert len(app.screen_stack) == 1, "no dialog was opened"

    run_app(tasks_path, ["f", "f", "f", "f", "f", "f", "f"], check)  # round to `aborted`


def test_the_aborted_filter_shows_what_was_given_up_on(tmp_path):
    tasks_path = aborted_campaign(tmp_path)

    def check(app: ViewApp) -> None:
        assert STATE_FILTERS[app.state_filter] == "aborted"
        assert rows(app) == ["sleep/arm=x/cases/b", "sleep/arm=y/cases/b"]

    run_app(tasks_path, ["F"], check)  # backwards from `all`: the last filter


def test_a_factor_filters_by_name_and_a_lone_state_gets_a_hint(tmp_path):
    tasks_path = build_sleeper(tmp_path)

    def check(app: ViewApp) -> None:
        assert rows(app) == []  # nothing has been killed, or run at all
        said = [n.message for n in app._notifications]
        assert said == ["state=killed leaves out failed tasks; state=failed|killed takes both"]

    typed = [
        "equals_sign" if c == "=" else "space" if c == " " else c for c in "arm=y state=killed"
    ]
    run_app(tasks_path, ["slash", *typed, "enter"], check)


def test_a_summary_is_said_to_be_where_the_outcomes_came_from(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)  # ends with postprocess/1/summary.json

    def check(app: ViewApp) -> None:
        assert app.poller.summarised == 4
        summary = str(app.query_one("#summary", Static).render())
        assert "4 outcomes are from the campaign's summary.json" in summary

    run_app(tasks_path, [], check)


def test_the_menu_copies_the_run_directory_and_the_command(tmp_path):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    first = json.loads(tasks_path.read_text())["tasks"][0]

    def check_path(app: ViewApp) -> None:
        assert app.clipboard == first["run_dir"]
        said = [n.message for n in app._notifications]
        assert said == ["run directory sent to the terminal's clipboard"]  # no jargon

    run_app(tasks_path, ["o", "p"], check_path)

    def check_command(app: ViewApp) -> None:
        assert "sleeper.py --seconds 0.1 --arm x" in app.clipboard

    run_app(tasks_path, ["o", "c"], check_command)


def test_archiving_what_the_filter_shows(tmp_path, monkeypatch):
    """Filter on an arm first, archive after: only that arm's runs are in the file."""
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(archive, "default_directory", lambda: out)  # never the real home

    async def main() -> None:
        app = ViewApp(tasks_path, slurm=False, interval=60)
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            for key in ["slash", *"arm=*x", "enter", "z"]:
                await pilot.press(key)
                await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ArchiveScreen)
            assert "2 tasks (filter: arm=*x)" in screen.job.label
            await pilot.press("enter")  # the default name, in the default directory
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(screen.query_one("#status", Static).render())
            assert status.startswith("wrote ")
            await pilot.press("escape")
            await pilot.press("q")

    asyncio.run(main())
    (written,) = (tmp_path / "out").glob("*-2-runs-*.tgz")
    got = names(written)
    assert any("arm=x" in n for n in got)
    assert not any("arm=y" in n for n in got)


def test_the_archive_form_says_why_it_refused_and_stays_open(tmp_path, monkeypatch):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(archive, "default_directory", lambda: out)
    (tmp_path / "taken.tgz").write_text("mine")

    async def main() -> None:
        app = ViewApp(tasks_path, slurm=False, interval=60)
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            for key in ["o", "a"]:
                await pilot.press(key)
                await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ArchiveScreen)
            box = screen.query_one("#dest", Input)
            box.value = str(tmp_path / "taken.tgz")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, ArchiveScreen)  # still the form: change the name
            assert "exists already" in str(screen.query_one("#status", Static).render())
            assert box.display
            await pilot.press("escape")
            await pilot.press("q")

    asyncio.run(main())
    assert (tmp_path / "taken.tgz").read_text() == "mine"


def test_the_menu_has_the_task_operations_only_and_marks_the_keys(tmp_path):
    from textual.widgets import OptionList

    tasks_path = build_sleeper(tmp_path, seconds=0.1)

    def check(app: ViewApp) -> None:
        options = app.screen.query_one(OptionList)
        lines = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
        assert [line.split()[0] for line in lines] == ["p", "c", "l", "a"]
        assert not any("(" in line for line in lines), "keys are marked as the footer does"
        assert "archive shown" not in "".join(lines)  # that is on the table

    run_app(tasks_path, ["o"], check)


def test_archive_shown_is_on_the_table_footer(tmp_path):
    tasks_path = build_sleeper(tmp_path)

    def check(app: ViewApp) -> None:
        assert any(isinstance(b, Binding) and b.action == "archive_shown" for b in app.BINDINGS)

    run_app(tasks_path, [], check)


def test_the_archive_screen_warns_about_a_git_repository_and_asks_twice(tmp_path, monkeypatch):
    tasks_path = build_sleeper(tmp_path, seconds=0.1)
    local.run_local(tasks_path, jobs=2)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(archive, "default_directory", lambda: repo)

    async def main() -> None:
        app = ViewApp(tasks_path, slurm=False, interval=60)
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("z")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, ArchiveScreen)
            assert "git repository" in str(screen.query_one("#warning", Static).render())
            await pilot.press("enter")  # the first press only warns
            await pilot.pause()
            assert not list(repo.glob("*.tgz"))
            await pilot.press("enter")  # the second means it
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert len(list(repo.glob("*.tgz"))) == 1
            await pilot.press("escape")
            await pilot.press("q")

    asyncio.run(main())


@pytest.mark.parametrize(
    ("done", "total", "bar"),
    [(0, 10, "░" * 10), (5, 10, "█" * 5 + "░" * 5), (10, 10, "█" * 10), (0, 0, "█" * 10)],
)
def test_the_progress_bar_is_drawn_in_blocks(done, total, bar):
    assert progress_bar(done, total, width=10) == bar
