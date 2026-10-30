"""Table factors: named levels, each a list of tokens spliced into the command.

The acceptance check is the config that asked for them: the lifting experiment's
twelve spelled-out programs must expand to exactly the argv, in exactly the
order, of one program and two factor tables.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scut import cli, config
from scut.model import Config, ListFactor

HEAD = """
experiment_root = "${root}/experiments"

[input.cases]
arguments = ["std", "path|${root}/inputs/${glob}"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""

LIFTING = """
[factors.lifting]
base      = ["-n", "0"]
lift-cp26 = ["-n", "5", "--cp26-lifting-behavior"]
"""


def setup(tmp_path: Path, body: str, inputs=("a.dzn", "b.dzn")) -> Path:
    for rel in inputs:
        p = tmp_path / "inputs" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(HEAD + body)
    return cfg


def build(tmp_path: Path, cfg: Path, *extra: str) -> int:
    return cli.main(["build", str(cfg), f"-Droot={tmp_path}", "-Dglob=*.dzn", *extra])


def tasks_json(tmp_path: Path) -> Path:
    return tmp_path / "experiments" / "latest" / "tasks.json"


def built(tmp_path: Path, body: str, *extra: str) -> dict:
    assert build(tmp_path, setup(tmp_path, body), *extra) == 0
    return json.loads(tasks_json(tmp_path).read_text())


def load(tmp_path: Path, body: str) -> Config:
    cfg, *_ = config.load(setup(tmp_path, body), [f"root={tmp_path}", "glob=*.dzn"])
    return cfg


# --------------------------------------------------------------------------
# Acceptance: the lifting experiment, reduced to two levels per factor
# --------------------------------------------------------------------------

SOLVERS = {
    "pumpkin-ub": ["--solver", "pumpkin", "--solver-flags=-f"],
    "cp-sat-lb": [
        "--solver",
        "cp-sat",
        "--solver-flags",
        '-v --params "optimize_with_core:true use_strong_propagation_in_disjunctive:true"',
    ],
}
LIFTINGS = {"base": ["-n", "0"], "lift-cp26": ["-n", "5", "--cp26-lifting-behavior"]}


def _command(lifting: list[str], solver: list[str]) -> list[str]:
    return [
        "${project_dir}/main.py",
        "--lifting-solver",
        "gurobi",
        *lifting,
        "-p",
        "100",
        *solver,
        "-t",
        "3600000",
    ]


def _toml(tokens: list[str]) -> str:
    return json.dumps(tokens)  # a JSON list of strings is a TOML array


SPELLED_OUT = "".join(
    f"\n[program.{lname}-{sname}]\ncommand = {_toml(_command(ltoks, stoks))}\noutput_envs = true\n"
    for sname, stoks in SOLVERS.items()
    for lname, ltoks in LIFTINGS.items()
)

TABLES = (
    "\n[factors.solver]\n"
    + "".join(f"{name} = {_toml(toks)}\n" for name, toks in SOLVERS.items())
    + "\n[factors.lifting]\n"
    + "".join(f"{name} = {_toml(toks)}\n" for name, toks in LIFTINGS.items())
    + f"\n[program.main]\ncommand = {_toml(_command(['${lifting}'], ['${solver}']))}"
    + "\noutput_envs = true\n"
)


def test_tables_expand_exactly_as_the_spelled_out_programs(tmp_path):
    old = built(tmp_path / "old", SPELLED_OUT, f"-Dproject_dir={tmp_path}")
    new = built(tmp_path / "new", TABLES, f"-Dproject_dir={tmp_path}")

    def argv(data: dict) -> list[list[str]]:
        return [[*t["command"][:-1], Path(t["file"]).name] for t in data["tasks"]]

    assert argv(new) == argv(old), "same argv, in the same order, for every input"
    assert len(new["tasks"]) == 8
    assert new["variants_per_instance"] == old["variants_per_instance"] == 4
    first = new["tasks"][0]
    assert first["id"] == "main/solver=pumpkin-ub+lifting=base/cases/a"
    assert first["factors"] == {"solver": "pumpkin-ub", "lifting": "base"}
    assert old["tasks"][0]["id"] == "base-pumpkin-ub/cases/a"
    assert new["factors"] == {"solver": list(SOLVERS), "lifting": list(LIFTINGS)}
    assert new["level_tokens"] == {"solver": SOLVERS, "lifting": LIFTINGS}
    assert "level_tokens" not in old


# --------------------------------------------------------------------------
# The splice
# --------------------------------------------------------------------------


def test_a_level_splices_its_tokens_and_an_empty_one_none(tmp_path):
    data = built(
        tmp_path,
        """
[factors.check]
off = []
on  = ["--check", "--strict"]

[program.p]
command = ["prog", "${check}", "--out", "x", "$check"]
""",
    )
    commands = [t["command"] for t in data["tasks"][:2]]
    path = str(tmp_path / "inputs" / "a.dzn")
    assert commands == [
        ["prog", "--out", "x", "std", path],
        ["prog", "--check", "--strict", "--out", "x", "--check", "--strict", "std", path],
    ]


def test_define_variables_in_a_level_are_substituted(tmp_path):
    data = built(
        tmp_path,
        """
[factors.model]
small = ["--model", "${models}/small.mzn"]

[program.p]
command = ["prog", "${model}"]
""",
        "-Dmodels=/m",
    )
    assert data["tasks"][0]["command"][:3] == ["prog", "--model", "/m/small.mzn"]
    assert data["level_tokens"] == {"model": {"small": ["--model", "/m/small.mzn"]}}


def test_list_and_table_factors_combine_in_file_order(tmp_path):
    data = built(
        tmp_path,
        """
[factors]
seed = [1, 2]

[factors.lifting]
off = []
on  = ["--lift"]

[program.p]
command = ["prog", "--seed=${seed}", "${lifting}"]
""",
    )
    tasks = data["tasks"][:4]
    assert [t["factors"] for t in tasks] == [
        {"seed": 1, "lifting": "off"},
        {"seed": 1, "lifting": "on"},
        {"seed": 2, "lifting": "off"},
        {"seed": 2, "lifting": "on"},
    ], "file order, rightmost fastest"
    assert [t["command"][1:-2] for t in tasks] == [
        ["--seed=1"],
        ["--seed=1", "--lift"],
        ["--seed=2"],
        ["--seed=2", "--lift"],
    ]
    assert tasks[1]["run_dir"] == str(
        tmp_path / "experiments" / "1" / "experiments" / "p" / "seed=1+lifting=on" / "cases" / "a"
    )
    assert data["level_tokens"] == {"lifting": {"off": [], "on": ["--lift"]}}


@pytest.mark.parametrize(
    "raw",
    [
        '[factors.lifting]\nbase = ["-n", "0"]\n[factors]\nseed = [1]\n',
        'factors.lifting.base = ["-n", "0"]\nfactors.seed = [1]\n',
        '[factors]\nlifting = { base = ["-n", "0"] }\nseed = [1]\n',
        # Not TOML until substituted; and a table header is a factor, its keys are levels.
        '[factors.lifting]\nbase = ["${solver_dir}/x"]\n[factors]\nseed = [${seeds}]\n',
    ],
)
def test_factor_names_are_read_however_toml_spells_them(raw):
    assert config.declared_factor_names(raw, Path("sweep.toml")) == ["lifting", "seed"]


def test_a_variable_can_supply_a_list_factor_s_levels(tmp_path):
    """``arm = [${arms}]`` is TOML only after substitution; configs rely on it."""
    data = built(
        tmp_path,
        '[factors]\narm = [${arms}]\n[program.p]\ncommand = ["prog", "--arm=${arm}"]\n',
        '-Darms="x", "y"',
    )
    assert data["factors"] == {"arm": ["x", "y"]}
    assert [t["command"][1] for t in data["tasks"][:2]] == ["--arm=x", "--arm=y"]


def test_a_document_that_is_not_toml_is_refused_before_substitution():
    with pytest.raises(config.ScutError, match=r"sweep\.toml is not valid TOML"):
        config.declared_factor_names("[factors]\nseed = [1\n", Path("sweep.toml"))


def test_a_value_for_a_table_factor_is_refused(tmp_path):
    with pytest.raises(config.ScutError, match=r"\['lifting'\] are \[factors\]"):
        config.load(
            setup(tmp_path, LIFTING + '[program.p]\ncommand = ["prog", "${lifting}"]\n'),
            [f"root={tmp_path}", "glob=*.dzn", "lifting=x"],
        )


# --------------------------------------------------------------------------
# Refusals
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "match"),
    [
        # Inside a larger token, Template would put the level *name* there.
        (LIFTING + '[program.p]\ncommand = ["prog", "--x=${lifting}"]\n', r"inside a larger token"),
        (LIFTING + '[program.p]\ncommand = ["prog", "-$lifting"]\n', r"\[program\.p\] token"),
        ("[factors.lifting]\n", r"at least one level"),
        ("[factors]\nlifting = []\n", r"non-empty list of levels, or a \[factors\.lifting\]"),
        ('[factors.lifting]\n"-n" = []\n', r"'-n' is not usable"),
        ('[factors.lifting]\n".hidden" = []\n', r"'.hidden' is not usable"),
        ('[factors.lifting]\n"a b" = []\n', r"'a b' is not usable"),
        ('[factors.lifting]\n"a/b" = []\n', r"'a/b' is not usable"),
        ('[factors.lifting]\nbase = "-n 0"\n', r"must be a list of command tokens"),
        ("[factors.lifting]\nbase = [0]\n", r"must be a list of command tokens"),
        ("[factors]\nlifting = [[0]]\n", r"level \[0\] must be a string, number or boolean"),
        ("[factors]\nlifting = [{ a = 0 }]\n", r"use a \[factors\.lifting\] table"),
        # No nesting: a level's tokens are final.
        ('[factors]\nn = [0, 5]\n[factors.lifting]\nlift = ["-n", "${n}"]\n', r"refers to \$\{n\}"),
        ('[factors.lifting]\nlift = ["${input}"]\n', r"refers to \$\{input\}"),
    ],
)
def test_refusals(tmp_path, body, match):
    if "[program." not in body:
        body += '[program.p]\ncommand = ["prog", "${lifting}"]\n'
    with pytest.raises(config.ScutError, match=match):
        load(tmp_path, body)


def test_a_list_factor_inside_a_token_still_works(tmp_path):
    cfg = load(tmp_path, '[factors]\nn = [0]\n[program.p]\ncommand = ["prog", "-n=${n}"]\n')
    assert cfg.level_tokens() == {}
    assert cfg.factors == {"n": ListFactor(levels=[0])}


# --------------------------------------------------------------------------
# build --extend
# --------------------------------------------------------------------------

PROGRAM = '[program.p]\ncommand = ["prog", "${lifting}"]\n'


def extend(tmp_path: Path, cfg: Path, capsys, *extra: str) -> tuple[int, dict]:
    capsys.readouterr()
    code = build(tmp_path, cfg, "--extend", str(tasks_json(tmp_path)), "--json", *extra)
    return code, json.loads(capsys.readouterr().out)


def test_extend_with_a_new_level_is_a_new_arm(tmp_path, capsys):
    cfg = setup(tmp_path, LIFTING + PROGRAM)
    assert build(tmp_path, cfg) == 0
    cfg.write_text(HEAD + LIFTING + 'lift = ["-n", "5"]\n' + PROGRAM)

    code, out = extend(tmp_path, cfg, capsys)
    assert code == 1
    assert "new arms" in out["error"]
    assert "lift" not in json.loads(tasks_json(tmp_path).read_text())["level_tokens"]["lifting"]

    code, out = extend(tmp_path, cfg, capsys, "--allow-new-arms")
    assert code == 0
    assert out["added"] == 2
    data = json.loads(tasks_json(tmp_path).read_text())
    assert data["factors"]["lifting"] == ["base", "lift-cp26", "lift"]
    assert data["level_tokens"]["lifting"]["lift"] == ["-n", "5"], "its tokens are recorded"
    added = [t for t in data["tasks"] if t["factors"]["lifting"] == "lift"]
    assert [t["command"][1:3] for t in added] == [["-n", "5"], ["-n", "5"]]


def test_extend_refuses_changed_level_tokens(tmp_path, capsys):
    """A renamed flag must not silently join an old campaign under the old name."""
    cfg = setup(tmp_path, LIFTING + PROGRAM)
    assert build(tmp_path, cfg) == 0
    before = tasks_json(tmp_path).read_text()
    cfg.write_text(HEAD + LIFTING.replace('"--cp26-lifting-behavior"', '"--cp26"') + PROGRAM)

    code, out = extend(tmp_path, cfg, capsys, "--allow-new-arms")
    assert code == 1
    assert "lifting=lift-cp26" in out["error"]
    assert "changed its command" in out["error"]
    assert tasks_json(tmp_path).read_text() == before
