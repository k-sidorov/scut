"""The entry point refuses every platform but Linux, before the CLI loads."""

from __future__ import annotations

import subprocess
import sys

import pytest

from scut import entry


@pytest.mark.parametrize(
    ("platform", "says"),
    [
        ("win32", "WSL2"),
        ("darwin", "issues/38"),
        ("freebsd14", "Linux only"),
    ],
)
def test_other_platforms_are_refused_with_a_way_forward(monkeypatch, capsys, platform, says):
    monkeypatch.setattr(sys, "platform", platform)
    assert entry.main(["--help"]) == 1
    err = capsys.readouterr().err
    assert says in err
    assert "usage:" not in err, "the refusal comes before argparse"


def test_linux_runs_the_cli(capsys):
    assert entry.main(["agent-help"]) == 0
    assert capsys.readouterr().out


def test_the_entry_point_does_not_import_the_cli_before_the_check():
    """`scut.cli` imports `fcntl`, which Windows lacks: importing it first would
    turn the refusal into a traceback."""
    code = "import sys, scut.entry; print(*sorted(sys.modules))"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.split()
    assert "scut.cli" not in out
    assert "fcntl" not in out


def test_the_scut_command_goes_through_the_check():
    import tomllib
    from pathlib import Path

    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert pyproject["project"]["scripts"]["scut"] == "scut.entry:main"
