"""The project briefing at the end of `scut agent-help` (#43)."""

from __future__ import annotations

from pathlib import Path

import pytest

from scut import cli
from scut.agents import briefing

#: A constant here on purpose: raising it is a reviewed change, not drift.
BRIEFING_MAX_LINES = 40

CONFIG = """\
experiment_root = "${{root}}/experiments"

[input.cases]
arguments = ["x", "path|${{root}}/inputs/*.txt"]

[factors]
seed = [1, 2]

[program.{name}]
command = ["true", "${{seed}}"]

[dependency.self]
file = "${{root}}/inputs/a.txt"

[slurm]
experiment_name = "{name}"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def checkout(tmp_path: Path, n: int) -> Path:
    root = tmp_path / "project"
    (root / "inputs").mkdir(parents=True)
    (root / "inputs" / "a.txt").write_text("x")
    (root / "pyproject.toml").write_text('[project]\nname = "not-a-config"\n')
    for i in range(n):
        (root / f"c{i}.toml").write_text(CONFIG.format(name=f"p{i}"))
    return root


def test_the_briefing_lists_configs_and_the_campaigns_built_from_them(tmp_path, monkeypatch):
    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    found = briefing.brief(root)
    assert [c.path for c in found.configs] == ["c0.toml"], "pyproject.toml is not a config"
    (c,) = found.configs
    assert (c.config.inputs, c.config.programs) == (["cases"], ["p0"])
    assert c.missing == ["root"]
    assert c.stored == []
    assert found.campaigns == []

    assert cli.main(["build", "c0.toml", f"-Droot={root}", "--no-input"]) == 0
    found = briefing.brief(root)
    (campaign,) = found.campaigns
    assert campaign.counts == {"pending": 2}
    assert not campaign.halted


def test_the_briefing_is_part_of_agent_help_and_can_be_left_out(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(checkout(tmp_path, 1))
    assert cli.main(["agent-help"]) == 0
    assert "## This checkout:" in capsys.readouterr().out
    assert cli.main(["agent-help", "--no-brief"]) == 0
    assert "## This checkout:" not in capsys.readouterr().out


def test_a_large_project_still_briefs_in_a_screen(tmp_path, monkeypatch):
    root = checkout(tmp_path, 25)
    monkeypatch.chdir(root)
    for i in range(15):
        assert cli.main(["build", f"c{i}.toml", f"-Droot={root}", "--no-input"]) == 0
    text = briefing.brief(root).text()
    assert len(text.splitlines()) <= BRIEFING_MAX_LINES, text
    assert "and 15 more" in text  # configs
    assert "and 5 more" in text  # campaigns
    full = briefing.brief(root, show_all=True).text()
    assert "more" not in full
    assert full.count(".toml:") == 25


# --------------------------------------------------------------------------
# Reading a config without its values (the agent briefing's view of one)
# --------------------------------------------------------------------------


def test_a_config_is_read_without_its_values(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        "# a comment with ${not_a_variable}\n"
        'experiment_root = "${scratch}/exp"\n'
        '[input.cases]\narguments = ["x", "path|${data}/*.txt"]\n'
        "[factors]\nseed = [1, 2, 3]\n"
        "[factors.arm]\nbase = []\nlift = ['-n', '5']\n"
        '[program.run]\ncommand = ["${here}/prog", "${seed}", "${arm}", "${input}"]\n'
        '[dependency.prog]\nfile = "${here}/prog"\n'
    )
    found = briefing.read_unresolved(p)
    assert found is not None
    assert found.inputs == ["cases"]
    assert found.programs == ["run"]
    assert found.factors == {"seed": 3, "arm": 2}
    assert found.variables == ["scratch", "data", "here"], "factors, ${input} and comments are not"
    assert found.dependencies == ["prog"]


@pytest.mark.parametrize(
    "text",
    ['[project]\nname = "x"\n', "not toml at all [", 'x = "${"\n', "[program.a]\ncommand = []\n"],
)
def test_what_is_not_a_config_reads_as_none(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text)
    assert briefing.read_unresolved(p) is None
