"""``scut build``'s form (#2): its preview, and the form under Textual's Pilot.

The line prompts are `test_variables.py`; these check that the form gives the
build what the prompts would, and that it falls back to them.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from test_variables import CONFIG, Answers, stored
from textual.widgets import Input, Label

from scut import cli, config, variables
from scut.tui import form, preview


@pytest.fixture
def project(tmp_path):
    data = tmp_path / "data"
    (data / "sub").mkdir(parents=True)
    for name in ("i1.dzn", "sub/i2.dzn", "sub/i3.dzn", "other.txt"):
        (data / name).write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(CONFIG)
    return tmp_path, cfg


def plan_of(cfg: Path, *defines: str, **kw) -> config.Plan:
    return config.resolve(cfg, list(defines), **kw)


def test_resolve_lists_every_variable_in_file_order_with_its_source(project):
    tmp, cfg = project
    variables.save_stored(cfg, {"data": "/gone/away"})
    plan = plan_of(cfg, f"root={tmp}", "unused=1")
    got = [(v.name, v.source, v.value, v.lines) for v in plan.variables]
    assert got == [
        ("root", "define", str(tmp), (2,)),
        ("data", "stored", "/gone/away", (5,)),
        ("greeting", "missing", None, (8,)),
    ]
    assert plan.unused_defines == ("unused",)
    assert plan.missing() == ["greeting"]
    assert form.stale(plan.variables[1])
    assert plan_of(cfg, reprompt=True).variables[1].default == "/gone/away"


def test_preview_counts_per_pattern_then_the_whole_build(project):
    tmp, cfg = project
    plan = plan_of(cfg, f"root={tmp}")
    partial = preview.preview(plan, {"root": str(tmp), "data": "", "greeting": ""})
    assert partial.inputs[0].count is None
    assert partial.tasks is None

    some = preview.preview(plan, {"root": str(tmp), "data": str(tmp / "data"), "greeting": ""})
    assert some.inputs[0].count == 3
    assert some.inputs[0].variables == ("data",)
    assert some.tasks is None, "greeting still has no value"

    full = preview.preview(plan, {"root": str(tmp), "data": str(tmp / "data"), "greeting": "hi"})
    assert (full.tasks, full.arms, full.inputs_total, full.error) == (3, 1, 3, None)


def test_preview_says_why_it_would_not_build(project):
    tmp, cfg = project
    plan = plan_of(cfg, f"root={tmp}")
    got = preview.preview(plan, {"root": str(tmp), "data": str(tmp / "nothing"), "greeting": "x"})
    assert got.error == "[input.set_a] matches no files"


def test_preview_stops_at_the_cap_and_when_cancelled(project, monkeypatch):
    tmp, cfg = project
    plan = plan_of(cfg, f"root={tmp}")
    values = {"root": str(tmp), "data": str(tmp / "data"), "greeting": "x"}
    monkeypatch.setattr(preview, "CAP", 2)
    capped = preview.preview(plan, values)
    assert capped.inputs[0].capped
    assert capped.inputs[0].describe() == "≥ 2 files"
    assert capped.tasks is None
    monkeypatch.setattr(preview, "CAP", 100)
    with pytest.raises(preview.Cancelled):
        preview.preview(plan, values, cancelled=lambda: True)


def drive(plan: config.Plan, *keys: str, check=None):
    """Run the form under Pilot; -> what it returned."""

    async def main():
        app = form.BuildForm(plan, "test")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for key in keys:
                await pilot.press(key)
            if app.is_running:
                # Skip the debounce rather than sleep through it: run the preview now.
                app.run_preview()
            await app.workers.wait_for_complete()
            await pilot.pause()
            if check is not None:
                check(app)
            if app.is_running:
                await pilot.press("escape")
        return app.return_value

    return asyncio.run(main())


def test_form_focuses_the_missing_row_locks_defines_and_returns_what_was_typed(project):
    tmp, cfg = project
    variables.save_stored(cfg, {"data": str(tmp / "data")})
    plan = plan_of(cfg, f"root={tmp}")

    def check(app):
        assert app.query_one("#v-root", Input).disabled
        assert app.query_one("#s-greeting", Label).render().plain == "typed"
        assert "3 files" in str(app.query_one("#c-data").render())
        assert "3 tasks" in str(app.query_one("#total").render())

    # Focus starts on the missing row; Enter on the last row builds.
    got = drive(plan, *"hello", check=check)
    assert got is None, "nothing returned before Enter"
    assert drive(plan, *"hello", "enter") == {"greeting": "hello"}


def test_form_refuses_an_empty_value_and_esc_aborts(project):
    tmp, cfg = project
    plan = plan_of(cfg, f"root={tmp}")

    def still_open(app):
        assert app.is_running

    drive(plan, "enter", "enter", check=still_open)
    assert drive(plan, "escape") is None


def test_tab_completes_a_path(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.chdir(tmp)
    plan = plan_of(cfg, f"root={tmp}")

    def check(app):
        assert app.query_one("#v-data", Input).value == "data/"

    drive(plan, "d", "a", "tab", check=check)


def test_build_uses_the_form_and_stores_only_after_success(project, monkeypatch, capsys):
    tmp, cfg = project
    monkeypatch.setattr(form, "available", lambda: True)
    seen = []

    def fake_ask(plan, title):
        seen.append([v.name for v in plan.variables])
        return {"data": str(tmp / "data"), "greeting": "hi"}

    monkeypatch.setattr(form, "ask", fake_ask)
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 0
    assert seen == [["root", "data", "greeting"]]
    data = json.loads((tmp / "experiments" / "latest" / "tasks.json").read_text())
    assert data["variable_sources"] == {"root": "define", "data": "prompt", "greeting": "prompt"}
    assert stored(cfg) == {"data": str(tmp / "data"), "greeting": "hi"}
    err = capsys.readouterr().err
    assert f"equivalent: scut build {cfg} -Droot={tmp} -Ddata={tmp / 'data'} -Dgreeting=hi" in err


def test_an_aborted_form_stores_nothing(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.setattr(form, "available", lambda: True)
    monkeypatch.setattr(form, "ask", lambda plan, title: None)
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 1
    assert stored(cfg) == {}


def test_a_broken_form_falls_back_to_the_prompts(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.setattr(form, "available", lambda: True)

    def broken(plan, title):
        raise RuntimeError("no terminal after all")

    monkeypatch.setattr(form, "ask", broken)
    ans = Answers(monkeypatch, str(tmp / "data"), "hello")
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 0
    assert len(ans.prompts) == 2


def test_no_tui_and_no_terminal_mean_no_form(monkeypatch):
    monkeypatch.setenv("SCUT_NO_TUI", "1")
    assert not form.available()
    monkeypatch.delenv("SCUT_NO_TUI")
    assert not form.available(), "pytest's stdin is not a terminal"


def test_interactive_and_no_input_are_refused_together(project):
    tmp, cfg = project
    assert cli.main(["build", str(cfg), "-i", "--no-input", f"-Droot={tmp}"]) == 1
