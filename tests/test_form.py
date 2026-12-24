"""``scut build``'s form (#2): its preview, and the form under Textual's Pilot.

The line prompts are `test_variables.py`; these check that the form gives the
build what the prompts would, and that it falls back to them.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import pytest
from rich.console import Console
from test_dependencies import make_repo, plain_git  # noqa: F401 -- a fixture, used by name
from test_variables import CONFIG, Answers, stored
from textual.css.scalar import Scalar
from textual.widgets import Input, Label

from scut import cli, config, variables
from scut.tui import form, form_text, form_widgets, preview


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
    return config.Plan.resolve(cfg, list(defines), **kw)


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
    assert form_widgets.stale(plan.variables[1])
    assert plan_of(cfg, reprompt=True).variables[1].default == "/gone/away"


def test_preview_counts_tasks_once_the_globs_are_filled(project):
    tmp, cfg = project
    plan = plan_of(cfg, f"root={tmp}")
    partial = preview.preview(plan, {"root": str(tmp), "data": "", "greeting": ""})
    assert partial.inputs[0].count is None
    assert partial.inputs[0].describe() == "waiting for ${data}"
    assert partial.tasks is None
    assert partial.waiting() == ("data",)

    # ${greeting} is only a command token: it decides whether the build
    # works, not how many tasks it makes.
    some = preview.preview(plan, {"root": str(tmp), "data": str(tmp / "data"), "greeting": ""})
    assert (some.files, some.arms.count, some.tasks) == (3, 1, 3)
    assert (some.complete, some.unfilled) == (False, ("greeting",))

    full = preview.preview(plan, {"root": str(tmp), "data": str(tmp / "data"), "greeting": "hi"})
    assert (full.tasks, full.complete, full.error) == (3, True, None)


ARMS = """
experiment_root = "/x"
[input.a]
arguments = ["std", "path|${data}/*"]
[input.b]
arguments = ["max", "path|${other}/*"]
[program.p]
command = ["${solver_path}", "${solver}", "--seed=${seed}"]
[program.q]
command = ["q", "${solver}", "--seed=${seed}"]
[factors]
seed = [${seeds}]
[factors.solver]
fast = ["-f"]
slow = []
mid = ["-m", "${level}"]
[slurm]
experiment_name = "t"
partition = "p"
account = "a"
[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def test_arms_wait_only_for_values_that_could_change_them(tmp_path):
    for d in ("a", "b"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "f").write_text("x")
    cfg = tmp_path / "arms.toml"
    cfg.write_text(ARMS)
    plan = plan_of(cfg)
    values = {"data": str(tmp_path / "a"), "other": "", "solver_path": "", "seeds": "", "level": ""}
    half = preview.preview(plan, values)
    # ${seeds} is TOML, outside a string: it could add levels.  ${level} is
    # inside one, and ${solver_path} is a token: neither can.
    assert half.arms.waiting == ("seeds",)
    assert [c.describe() for c in half.inputs] == ["1 file", "waiting for ${other}"]
    assert half.waiting() == ("other", "seeds")

    values |= {"other": str(tmp_path / "b"), "seeds": "1, 2, 3"}
    got = preview.preview(plan, values)
    assert got.arms.count == 2 * 3 * 3
    assert got.arms.detail == preview.TIMES.join(["2 programs", "seed 3", "solver 3"])
    assert (got.files, got.tasks, got.complete) == (2, 36, False)


def test_a_placeholder_in_a_string_is_told_from_one_in_code():
    line = config.uncommented('x = "a#b" + ${v}  # see ${w}').rstrip()
    assert line == 'x = "a#b" + ${v}'
    assert not preview.in_string(line, line.index("${v}"))
    assert preview.in_string('k = "${v}"', 5)
    assert preview.in_string('k = "\\" ${v}"', 8), "an escaped quote does not close"
    assert preview.in_string("k = '\\${v}'", 7)
    assert not preview.in_string("k = '\\' ${v}", 8), "no escapes in a literal string"


def test_the_preview_reads_placeholders_as_the_build_does(tmp_path):
    """Only ``${name}`` is a placeholder, ``$$`` is a ``$``, and a comment holds none:
    the form must not wait for, nor fill, anything the build would leave alone."""
    assert preview.names_in("awk '{print $1}' $HOME ${x} $${y}") == ("x",)
    data = tmp_path / "d"
    data.mkdir()
    (data / "f$1").write_text("x")
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        ARMS.replace('"path|${other}/*"', '"path|${data}/f$$1"').replace(
            "seed = [${seeds}]", "seed = [${seeds}]  # or ${unused}"
        )
    )
    plan = plan_of(cfg)
    assert "unused" not in [v.name for v in plan.variables]
    values = {v.name: "1" for v in plan.variables} | {"data": str(data)}
    got = preview.preview(plan, values)
    assert [c.describe() for c in got.inputs][-1] == "1 file", "$$1 globbed as $1"
    assert "unused" not in got.waiting()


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
    assert capped.inputs[0].count == preview.Censored(2)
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
        shown = str(app.query_one("#summary").render())
        assert shown.count("3 files") == 2, "the input once, and the tasks once"
        assert "3 = 3 files" in shown
        assert not app.query_one("#error").display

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


def test_names_fit_and_uses_are_shown_from_code(tmp_path):
    cfg = tmp_path / "long.toml"
    long_name = "${a_rather_long_variable_name}"
    code = CONFIG.replace('"${greeting}"]', f'"${{greeting}}", "{long_name}"]  # why')
    cfg.write_text(f"# usage: -Da_rather_long_variable_name={long_name}\n{code}")
    plan = plan_of(cfg, f"root={tmp_path}")

    def check(app):
        name = app.query_one("#rows .name", Label)
        assert name.size.width == len("${a_rather_long_variable_name}") + 2
        used = [str(w.render()) for w in app.query(".used")]
        # A comment is no use at all (only code is substituted), so the long
        # name is not first: find its row.
        long_use = next(u for u in used if "a_rather_long" in u)
        assert long_use.startswith("long.toml:9  command = "), "line 1 is a comment"
        assert "# why" not in long_use

    drive(plan, check=check)


def test_tab_completes_a_path(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.chdir(tmp)
    plan = plan_of(cfg, f"root={tmp}")

    def check(app):
        assert app.query_one("#v-data", Input).value == "data/"

    drive(plan, "d", "a", "tab", check=check)


def test_tab_lists_the_candidates_and_cycles_through_them(project, monkeypatch):
    tmp, cfg = project
    for name in ("run-a", "run-b"):
        (tmp / name).mkdir()
    monkeypatch.chdir(tmp)
    plan = plan_of(cfg, f"root={tmp}")

    async def main():
        app = form.BuildForm(plan, "test")
        async with app.run_test(size=(100, 30)) as pilot:
            box = app.query_one("#v-data", form_widgets.PathInput)
            listing = box.candidates
            box.focus()

            async def press(*keys):
                await pilot.press(*keys)
                await pilot.pause()
                return box.value

            def listed() -> str | None:
                return str(listing.render()) if listing.display else None

            # The shared part first, with what remains listed under the field.
            assert await press("r", "tab") == "run-"
            assert listed() == "run-a/  run-b/"
            assert await press("tab") == "run-a/"
            assert await press("tab") == "run-b/"
            assert await press("tab") == "run-a/", "round again"
            assert await press("shift+tab") == "run-b/"
            # Esc puts back what was there, and leaves the form open.
            assert await press("escape") == "run-"
            assert listed() is None
            assert app.is_running
            # Typing narrows the list.
            await press("tab", "b")
            assert listed() == "run-b/"
            # Enter takes a completion without moving to the next field.
            assert await press("tab") == "run-b/"
            await press("enter")
            assert listed() is None
            assert app.focused is box
            # With no list, Esc is the form's again.
            await press("escape")
            assert app.return_code == 0

    asyncio.run(main())


def test_too_many_candidates_are_counted_not_listed(project, monkeypatch):
    tmp, cfg = project
    for i in range(form_widgets.MAX_LISTED + 1):
        (tmp / f"run-{i:02d}").mkdir()
    monkeypatch.chdir(tmp)
    plan = plan_of(cfg, f"root={tmp}")

    def check(app):
        box = app.query_one("#v-data", form_widgets.PathInput)
        assert box.value == "run-", "a second Tab has nothing to cycle through"
        assert str(box.candidates.render()).startswith("25 candidates")
        assert app.focused is box

    drive(plan, "r", "tab", "tab", check=check)


def test_build_uses_the_form_and_stores_only_after_success(project, monkeypatch, capsys):
    tmp, cfg = project
    monkeypatch.setattr(form, "available", lambda: True)
    seen = []

    def fake_ask(plan, title, **kwargs):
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

    def broken(plan, title, **kwargs):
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


def test_a_stored_tilde_that_names_no_user_is_not_stale():
    assert not form_widgets.stale(config.Variable("v", "~no-such-user-here/x", "stored", (1,)))


def test_a_failing_preview_is_shown_not_fatal(project, monkeypatch):
    tmp, cfg = project
    plan = plan_of(cfg, f"root={tmp}")

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(form, "preview", broken)

    def check(app):
        assert app.is_running
        assert "RuntimeError: boom" in str(app.query_one("#error").render())

    drive(plan, *"hi", check=check)


def test_ctrl_t_a_click_and_ctrl_o_show_every_use(project):
    tmp, cfg = project
    cfg.write_text(CONFIG.replace('"${greeting}"]', '"${greeting}", "again: ${greeting}"]'))
    cfg.write_text(cfg.read_text() + '\n[dependency.d]\ncommand = ["echo", "${greeting}"]\n')
    plan = plan_of(cfg, f"root={tmp}", f"data={tmp / 'data'}")

    async def main():
        app = form.BuildForm(plan, "test")
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            uses = app.query_one("#u-greeting", form_widgets.Uses)
            assert "(+1 more)" in str(uses.render())
            await pilot.press("ctrl+t")
            shown = str(uses.render())
            assert "sweep.toml:8" in shown
            assert "sweep.toml:21" in shown
            assert "more" not in shown
            await pilot.click("#u-greeting")
            assert "(+1 more)" in str(uses.render())

            # ^O: all of them; with some expanded already, it expands the rest first.
            await pilot.press("ctrl+t")
            await pilot.press("ctrl+o")
            assert all(u.expanded for u in app.query(form_widgets.Uses))
            await pilot.press("ctrl+o")
            assert not any(u.expanded for u in app.query(form_widgets.Uses))
            await pilot.press("escape")

    asyncio.run(main())


def test_the_footer_stays_on_screen_however_many_variables(tmp_path):
    names = [f"v{i}" for i in range(15)]
    cfg = tmp_path / "many.toml"
    tokens = ", ".join(f'"${{{n}}}"' for n in names)
    cfg.write_text(CONFIG.replace('"${greeting}"]', f'"${{greeting}}", {tokens}]'))
    plan = plan_of(cfg, f"root={tmp_path}")

    async def main():
        app = form.BuildForm(plan, "test")
        async with app.run_test(size=(80, 24)) as pilot:
            app.run_preview()
            await app.workers.wait_for_complete()
            # The preview changes the footer; its new size is measured after a
            # layout, and the rows refitted after another (`BuildForm.fit`).
            # Wait for that fixed point, one idle at a time, not for a time.
            rows, footer = app.query_one("#rows"), app.query_one("#footer")
            for _ in range(50):
                await pilot.pause()
                room = 24 - footer.outer_size.height - form.INLINE_CHROME
                if rows.styles.max_height == Scalar.parse(str(max(room, form.MIN_ROWS))):
                    break
            await pilot.pause()
            assert rows.max_scroll_y > 0, "the rows scroll"
            assert app.query_one("#actions").region.bottom <= 24
            await pilot.press("escape")

    asyncio.run(main())


DEPENDENT = (
    CONFIG.replace('command = ["echo", "${greeting}"]', 'command = ["${tool}", "${greeting}"]')
    + """
[dependency.solver]
git = "${repo}"
expect = "${pin}"
"""
)


@pytest.mark.usefixtures("plain_git")
def test_dependencies_and_programs_are_checked_as_values_come_in(project):
    tmp, cfg = project
    cfg.write_text(DEPENDENT)
    repo = make_repo(tmp)
    tool = tmp / "tool.sh"
    tool.write_text("#!/bin/sh\n")
    plan = plan_of(cfg, f"root={tmp}", f"data={tmp / 'data'}", "greeting=hi")
    values = {"root": str(tmp), "data": str(tmp / "data"), "greeting": "hi"}

    empty = preview.preview(plan, {**values, "repo": "", "pin": "", "tool": ""})
    assert [(c.name, c.notes, c.waiting) for c in empty.checks] == [
        ("solver", (), ("repo", "pin")),
        ("alpha", (), ("tool",)),
    ]

    # The tree is looked at while its expect is still empty; the program
    # exists but cannot be run.
    half = preview.preview(plan, {**values, "repo": str(repo), "pin": "", "tool": str(tool)})
    solver, alpha = half.checks
    assert solver.waiting == ("pin",)
    assert [n.text for n in solver.notes][:1] == ["clean"]
    assert [n.level for n in alpha.notes] == ["warning"]
    assert "is not executable" in alpha.notes[0].text

    tool.chmod(0o755)
    wrong = preview.preview(plan, {**values, "repo": str(repo), "pin": "nope", "tool": str(tool)})
    assert wrong.checks[0].notes[0].level == "error"
    assert wrong.checks[1].notes[0].text == "tool.sh is executable"
    assert not wrong.complete, "the build would refuse the dependency"

    right = preview.preview(plan, {**values, "repo": str(repo), "pin": "v1", "tool": str(tool)})
    assert right.complete


def test_the_hook_at_the_end_is_checked_when_the_config_has_one(project):
    tmp, cfg = project
    plan = plan_of(cfg, f"root={tmp}", f"data={tmp / 'data'}", "greeting=hi")
    assert [c.section for c in preview.preview(plan, {}).checks] == ["program"]  # none asked for

    hooked = CONFIG + (
        '\n[postprocess]\ncommand = ["${report}", "${summary_json}"]\ntime_limit_minutes = 10\n'
    )
    cfg.write_text(hooked)
    report = tmp / "report.sh"
    report.write_text("#!/bin/sh\n")
    plan = plan_of(cfg, f"root={tmp}", f"data={tmp / 'data'}", "greeting=hi")
    values = {"root": str(tmp), "data": str(tmp / "data"), "greeting": "hi"}

    waiting = preview.preview(plan, {**values, "report": ""}).checks[-1]
    assert (waiting.section, waiting.name, waiting.waiting) == ("hook", "postprocess", ("report",))
    assert [n.text for n in waiting.notes] == [preview.SUMMARY_NOTE]

    hook = preview.preview(plan, {**values, "report": str(report)}).checks[-1]
    assert [(n.level, n.text) for n in hook.notes][1:] == [
        ("warning", f"{report} is not executable: the hook could not start it")
    ]
    report.chmod(0o755)
    hook = preview.preview(plan, {**values, "report": str(report)}).checks[-1]
    assert [n.text for n in hook.notes] == [preview.SUMMARY_NOTE, "report.sh is executable"]


def test_no_summary_and_no_command_leave_nothing_to_say_about_the_end(project):
    tmp, cfg = project
    cfg.write_text(CONFIG + "\n[postprocess]\nsummary = false\n")
    plan = plan_of(cfg, f"root={tmp}", f"data={tmp / 'data'}", "greeting=hi")
    assert [c.section for c in preview.preview(plan, {}).checks] == ["program"]


@pytest.mark.usefixtures("plain_git")
def test_the_form_shows_checks_and_passes_allow_dirty(project):
    tmp, cfg = project
    cfg.write_text(DEPENDENT)
    repo = make_repo(tmp)
    (repo / "src.txt").write_text("edited\n")
    plan = plan_of(
        cfg,
        f"root={tmp}",
        f"data={tmp / 'data'}",
        "greeting=hi",
        "tool=echo",
        f"repo={repo}",
        "pin=v1",
    )

    def shown(allow_dirty: bool) -> str:
        async def main():
            app = form.BuildForm(plan, "test", allow_dirty=allow_dirty)
            async with app.run_test(size=(120, 40)) as pilot:
                app.run_preview()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app.query_one("#row-dependency").display
                assert app.last is not None
                return app.last.checks

        checks = asyncio.run(main())
        console = Console(width=120, record=True, file=io.StringIO())
        console.print(form_text.check_lines([c for c in checks if c.section == "dependency"]))
        return console.export_text()

    assert "✗ dirty (in src.txt): the build will refuse" in shown(allow_dirty=False)
    assert "! dirty (in src.txt): --allow-dirty builds it" in shown(allow_dirty=True)
