"""``scut view`` under Textual's Pilot: no terminal, scripted key presses.

What the viewer must never do is part of what is tested: write ``tasks.json``
or touch its lock (taking it, even for a moment, could refuse a ``submit``).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from test_schedule import build_sleeper
from textual.widgets import DataTable, Static

from scut.submit import local
from scut.tui.app import DetailsScreen, ViewApp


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
    return [str(table.get_row_at(i)[0 if not app.plan_mode else 1]) for i in range(table.row_count)]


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
        titles = [str(w.border_title) for w in screen.query(Static) if w.border_title]
        assert titles[0] == "command"
        assert titles[1].startswith("events · ")  # the program's account, before scut's
        assert titles[2:4] == ["outcome.json", "stderr · last 3 lines"]
        assert screen.shown.outcome is not None
        assert screen.shown.outcome[0].value == "1"
        # `c` copied the command, as one line a shell can run.
        assert "sleeper.py --seconds 0.1 --arm y" in app.clipboard
        assert "\\" not in app.clipboard

    run_app(tasks_path, ["f", "enter", "c"], check_failed)
