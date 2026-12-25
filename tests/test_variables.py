"""Prompting for missing ``${name}`` values, and remembering only those.

The danger being guarded against is a store that quietly answers for you with
a value that is no longer true, so most of these pin *when* a stored value is
used, overridden, or announced -- not just that the round trip works.
"""

from __future__ import annotations

import json
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest

from scut import cli, variables
from scut.cli import prompt

CONFIG = """
experiment_root = "${root}/experiments"

[input.set_a]
arguments = ["std", "path|${data}/**/*.dzn"]

[program.alpha]
command = ["echo", "${greeting}"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


@pytest.fixture
def project(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "i1.dzn").write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(CONFIG)
    return tmp_path, cfg


class Answers:
    """Stands in for input(): hands out canned answers and records the prompts."""

    def __init__(self, monkeypatch, *answers):
        self.answers, self.prompts = list(answers), []
        monkeypatch.setattr(prompt, "available", lambda: True)
        monkeypatch.setattr("builtins.input", self)

    def __call__(self, prompt=""):
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"unexpected prompt {prompt!r}")
        return self.answers.pop(0)


def build(cfg: Path, *extra) -> dict:
    assert cli.main(["build", str(cfg), *extra]) == 0
    root = cfg.parent / "experiments" / "latest" / "tasks.json"
    return json.loads(root.read_text())


def stored(cfg: Path) -> dict:
    return variables.load_stored(cfg)


def test_emphasise_marks_only_that_name():
    # A bare $data is literal (issue #35), so only the braced one is marked.
    line = "$data ${data}/x ${database} $$data ${datum}"
    assert (
        prompt.emphasise(line, "data", "<", ">") == "$data <${data}>/x ${database} $$data ${datum}"
    )


def test_prompt_is_bold_on_a_terminal(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.setattr(prompt, "style_enabled", lambda: True)
    ans = Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")
    # The \001..\002 fences around the codes are readline's, never printed.
    shown = ans.prompts[0].replace("\001", "").replace("\002", "")
    b, r = prompt.BOLD, prompt.RESET
    assert shown.startswith(f"{b}${{data}}{r}  (sweep.toml:5: ")
    assert f'"path|{b}${{data}}{r}/**/*.dzn"' in shown


def test_prompts_in_file_order_and_stores_only_typed_values(project, monkeypatch):
    tmp, cfg = project
    ans = Answers(monkeypatch, str(tmp / "data"), "hello")
    data = build(cfg, f"-Droot={tmp}")

    assert [p.split("}")[0] for p in ans.prompts] == ["${data", "${greeting"]
    assert "sweep.toml:5" in ans.prompts[0], "the prompt says where the name is used"
    assert data["variable_sources"] == {"root": "define", "data": "prompt", "greeting": "prompt"}
    assert stored(cfg) == {"data": str(tmp / "data"), "greeting": "hello"}, (
        "a -D value must never be written to the store"
    )


def test_stored_values_are_reused_and_announced(project, monkeypatch, capsys):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    Answers(monkeypatch)  # any prompt now is a failure
    data = build(cfg, f"-Droot={tmp}")
    assert data["variable_sources"]["data"] == "stored"
    assert data["tasks"][0]["command"][:2] == ["echo", "hello"]
    err = capsys.readouterr().err
    assert "using stored data=" in err
    assert "using stored greeting=hello" in err


def test_define_beats_stored_and_is_not_written(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    Answers(monkeypatch)
    data = build(cfg, f"-Droot={tmp}", "-Dgreeting=bonjour")
    assert data["tasks"][0]["command"][1] == "bonjour"
    assert data["variable_sources"]["greeting"] == "define"
    assert stored(cfg)["greeting"] == "hello"


def test_reprompt_and_forget_ask_again_and_overwrite(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    ans = Answers(monkeypatch, "hi")
    build(cfg, f"-Droot={tmp}", "--forget", "greeting")
    assert len(ans.prompts) == 1
    assert stored(cfg)["greeting"] == "hi"

    ans = Answers(monkeypatch, str(tmp / "data"), "hey")
    build(cfg, f"-Droot={tmp}", "--reprompt")
    assert len(ans.prompts) == 2
    assert stored(cfg)["greeting"] == "hey"


def test_stale_absolute_path_warns(project, monkeypatch, capsys):
    tmp, cfg = project
    variables.save_stored(cfg, {"greeting": "/no/such/place", "data": str(tmp / "data")})
    build(cfg, f"-Droot={tmp}")
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "greeting=/no/such/place" in err
    assert "data=" in err
    assert err.count("does not exist") == 1, "only the non-resolving absolute path warns"


def test_empty_answer_is_asked_again(project, monkeypatch):
    tmp, cfg = project
    ans = Answers(monkeypatch, str(tmp / "data"), "", "  ", "hello")
    build(cfg, f"-Droot={tmp}")
    assert len(ans.prompts) == 4
    assert stored(cfg)["greeting"] == "hello"


def test_a_failed_build_stores_nothing(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "empty-glob"), "hello")  # 0 tasks -> die
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 1
    assert stored(cfg) == {}


def test_eof_at_prompt_aborts_and_stores_nothing(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.setattr(prompt, "available", lambda: True)

    def eof(prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 1
    assert stored(cfg) == {}


def test_without_a_terminal_the_error_names_every_missing_variable(project, capsys):
    tmp, cfg = project  # pytest's stdin is not a TTY
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 1
    err = capsys.readouterr().err
    assert "${data}" in err
    assert "${greeting}" in err
    assert "-Dgreeting=..." in err


def test_no_input_never_prompts(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch)
    assert cli.main(["build", str(cfg), f"-Droot={tmp}", "--no-input"]) == 1


def test_existing_relative_path_is_stored_absolute(project, monkeypatch):
    tmp, cfg = project
    monkeypatch.chdir(tmp)
    Answers(monkeypatch, "data", "not-a-path")
    build(cfg, f"-Droot={tmp}")
    assert stored(cfg) == {"data": str(tmp / "data"), "greeting": "not-a-path"}


def test_two_configs_in_one_directory_do_not_share_values(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    other = tmp / "other.toml"
    other.write_text(CONFIG.replace("${root}/experiments", "${root}/exp2"))
    ans = Answers(monkeypatch, str(tmp / "data"), "salut")
    assert cli.main(["build", str(other), f"-Droot={tmp}"]) == 0
    assert len(ans.prompts) == 2
    assert stored(cfg)["greeting"] == "hello"
    assert stored(other)["greeting"] == "salut"


def test_store_ignores_itself_in_git(project, monkeypatch):
    tmp, cfg = project
    subprocess.run(["git", "init", "-q", str(tmp)], check=True)
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")
    store = variables.store_path(cfg)
    assert store.exists()
    r = subprocess.run(["git", "-C", str(tmp), "check-ignore", "-q", str(store)], check=False)
    assert r.returncode == 0, ".scut/variables.toml must be gitignored"


def test_values_needing_escapes_round_trip(project):
    _, cfg = project
    tricky = {"a": 'quote " and \\ backslash', "b": "ünï\tcode"}
    variables.save_stored(cfg, tricky)
    assert stored(cfg) == tricky


def test_a_factor_however_declared_is_not_prompted_for(project, monkeypatch):
    """A factor taken for a variable would be prompted, stored, and then
    substituted for every level."""
    tmp, cfg = project
    # A top-level dotted key: valid TOML, which a line-based scan once missed.
    cfg.write_text("factors.seed = [1, 2]\n" + CONFIG.replace('"${greeting}"', '"${seed}"'))
    Answers(monkeypatch, str(tmp / "data"))
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 0
    assert stored(cfg) == {"data": str(tmp / "data")}


def test_completion_keeps_slashes_and_marks_directories(tmp_path):
    (tmp_path / "inputs" / "setA").mkdir(parents=True)
    (tmp_path / "inputs" / "setB.txt").write_text("")
    got = prompt.complete_path(f"{tmp_path}/inputs/se")
    assert got == [f"{tmp_path}/inputs/setA/", f"{tmp_path}/inputs/setB.txt"]


def test_completion_preserves_a_typed_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "proj").mkdir()
    assert prompt.complete_path("~/pr") == ["~/proj/"]


def no_readline(monkeypatch):
    """Prompts as without readline: a stored value is offered in brackets."""
    monkeypatch.setitem(sys.modules, "readline", None)  # `import readline` raises


def test_reprompt_offers_stored_values_and_enter_keeps_them(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")

    no_readline(monkeypatch)
    ans = Answers(monkeypatch, "", "hey")
    data = build(cfg, f"-Droot={tmp}", "--reprompt")
    assert ans.prompts[0].endswith(f"[{tmp / 'data'}]: ")
    assert ans.prompts[1].endswith("[hello]: ")
    assert stored(cfg) == {"data": str(tmp / "data"), "greeting": "hey"}
    assert data["variable_sources"]["data"] == "prompt", "confirmed at the prompt"


@pytest.mark.parametrize("backend", ["GNU readline", "libedit readline"])
def test_reprompt_prefills_the_line_only_where_readline_can(monkeypatch, backend):
    calls: list[object] = []
    hook: list[Callable[[], None] | None] = [None]
    rl = types.SimpleNamespace(
        __doc__=f"command line editing using {backend}",
        get_completer=lambda: None,
        get_completer_delims=lambda: " ",
        set_completer=lambda f: None,
        set_completer_delims=lambda d: None,
        parse_and_bind=lambda s: None,
        set_startup_hook=lambda f=None: hook.__setitem__(0, f),
        insert_text=calls.append,
    )
    monkeypatch.setitem(sys.modules, "readline", rl)
    monkeypatch.setattr(prompt, "available", lambda: True)
    monkeypatch.setattr(prompt, "style_enabled", lambda: False)

    gnu = backend.startswith("GNU")
    shown: list[str] = []

    def operator_presses_enter(text=""):
        shown.append(text)
        if hook[0] is not None:
            hook[0]()  # what GNU readline does before reading
        return calls[-1] if calls else ""

    monkeypatch.setattr("builtins.input", operator_presses_enter)
    got = prompt.ask(["rev"], {}, {"rev": "abc123"})
    assert got == {"rev": "abc123"}
    # libedit ignores the hook (seen on a pty), so the value goes in brackets.
    assert calls == (["abc123"] if gnu else [])
    assert ("[abc123]" in shown[0]) is not gnu
    assert hook[0] is None, "unhooked, so the next prompt starts empty"


DEPENDENCY_CONFIG = (
    CONFIG
    + """
[dependency.solver]
git = "${repo}"
expect = "${rev}"
"""
)


def test_a_refused_build_keeps_what_was_typed(project, monkeypatch, capsys):
    tmp, cfg = project
    for name, value in [
        ("GIT_CONFIG_GLOBAL", str(tmp / "no-gitconfig")),
        ("GIT_CONFIG_NOSYSTEM", "1"),
    ]:
        monkeypatch.setenv(name, value)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.org")
    repo = tmp / "repo"
    repo.mkdir()
    for argv in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "one"], ["tag", "v1"]):
        subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)
    cfg.write_text(DEPENDENCY_CONFIG)

    # A mangled hash: the dependency check refuses, but the paths were fine.
    Answers(monkeypatch, str(tmp / "data"), "hello", str(repo), "deadbeef")
    assert cli.main(["build", str(cfg), f"-Droot={tmp}"]) == 1
    assert stored(cfg) == {
        "data": str(tmp / "data"),
        "greeting": "hello",
        "repo": str(repo),
        "rev": "deadbeef",
    }
    assert "the build was refused; `scut build --reprompt`" in capsys.readouterr().err

    no_readline(monkeypatch)
    Answers(monkeypatch, "", "", "", "v1")  # confirm three, correct one
    data = build(cfg, f"-Droot={tmp}", "--reprompt")
    assert stored(cfg)["rev"] == "v1"
    assert data["dependencies"]["solver"]["git"]["expect"] == "v1"


def test_a_refused_extension_keeps_what_was_typed(project, monkeypatch):
    tmp, cfg = project
    Answers(monkeypatch, str(tmp / "data"), "hello")
    build(cfg, f"-Droot={tmp}")
    tasks = cfg.parent / "experiments" / "latest" / "tasks.json"

    # A new greeting would change the command of a task that already exists.
    Answers(monkeypatch, "bonjour")
    argv = ["build", str(cfg), f"-Droot={tmp}", "--forget", "greeting", "--extend", str(tasks)]
    assert cli.main(argv) == 1
    assert stored(cfg)["greeting"] == "bonjour"


def test_a_tilde_that_names_no_user_is_kept_as_typed():
    # Path("~?").expanduser() raises when there is no user "?"; the form
    # normalises every key press, and crashed on it.
    assert variables.normalise("~?") == "~?"
    assert variables.normalise("~no-such-user-here/x") == "~no-such-user-here/x"
