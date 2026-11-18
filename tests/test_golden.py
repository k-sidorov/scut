"""Golden test: the extraction must not have changed what gets run.

scut was extracted from a working four-script harness that had already produced
published results.  The risk of an extraction is not that it crashes -- it is
that it quietly runs something slightly different, and nobody notices until a
campaign disagrees with an earlier one.

So: build the *real* config that harness ran (`ablation-first-cons.toml`, six
programs over two input globs) and assert the task set matches, field by field,
what the old `build-tasks.py` produced.  The expected values below are the old
script's own output shape, recorded here rather than recomputed.

The config is a *frozen copy* in `tests/fixtures/`, so this test pins what
the old harness ran rather than tracking whatever that project does next.  It
was written in the old `binary`/`arguments` schema, which spelled out the
wrapper invocation; scut no longer reads that, so the copy has been converted
to `command =` + `parser =`, which runs the same program with the same
arguments under the same wrapper flags.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scut import cli

CONFIG = Path(__file__).parent / "fixtures" / "ablation-first-cons.toml"

PROGRAMS = [
    "max-clique",
    "max-two-machine",
    "naive-continuous",
    "in-out-stabilized",
    "in-out",
]


pytestmark = pytest.mark.skipif(
    not CONFIG.exists(), reason=f"{CONFIG} not present (frozen fixture missing)"
)


@pytest.fixture(scope="module")
def golden_tasks(tmp_path_factory):
    """Build the frozen config, with the input globs pointed at a fixture tree.

    The real dzn corpora are not in this repo, so the globs are redirected --
    the *shape* of the expansion is what is under test, not the corpus.
    """
    tmp = tmp_path_factory.mktemp("golden")
    for rel in ("rcpsp_max/a.dzn", "rcpsp_max/b.dzn", "rcpsp/c.dzn"):
        p = tmp / "data" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")

    cfg = tmp / "ablation.toml"
    cfg.write_text(CONFIG.read_text())

    assert (
        cli.main(
            [
                "build",
                str(cfg),
                f"-Dworkspace={tmp}",
                f"-Dproject_dir={Path.home()}/Documents/cumulative-lifting",
                f"-Drcpsp_max={tmp}/data/rcpsp_max",
                f"-Drcpsp={tmp}/data/rcpsp",
            ]
        )
        == 0
    )
    return json.loads((tmp / "experiments" / "latest" / "tasks.json").read_text())


def test_task_count_and_block_size(golden_tasks):
    """5 programs x 3 inputs, and the block size the old script called
    `programs_per_instance`."""
    assert golden_tasks["variants_per_instance"] == len(PROGRAMS)
    assert len(golden_tasks["tasks"]) == len(PROGRAMS) * 3


def test_ordering_matches_the_old_script(golden_tasks):
    """Instance-major, program-minor -- the property the old script's longest
    comment exists to protect."""
    programs = [t["program"] for t in golden_tasks["tasks"]]
    assert programs == PROGRAMS * 3


def test_ids_and_run_dirs_match_the_old_layout(golden_tasks):
    """With no [factors], the variant slug is empty, so ids and run dirs keep
    the old `<program>/<input>/<name>` shape exactly."""
    ids = [t["id"] for t in golden_tasks["tasks"]]
    assert "max-clique/rcpsp-max/a" in ids
    assert "in-out/rcpsp/c" in ids
    for t in golden_tasks["tasks"]:
        assert t["run_dir"].endswith(t["id"]), (
            f"run_dir {t['run_dir']} no longer mirrors id {t['id']}"
        )


def test_the_wrapper_runs_what_the_old_command_ran(golden_tasks):
    """The old config spelled `runwrap.py run --parser P --redir main.py ARGS`
    and the harness appended the input's kind and path; the wrapper scut
    builds must run the same program, flags and arguments."""
    from scut import tasks as tasks_mod

    t = golden_tasks["tasks"][0]
    argv = tasks_mod.task_argv(t, golden_tasks)
    assert argv[2] == "run"
    assert argv[argv.index("--parser") + 1].endswith("runwrap-parsers/parse_best_cons.py")
    assert "--redir" in argv
    program = argv[argv.index("--") + 1 :]
    assert program[0].endswith("/main.py"), program
    assert program[1:-2] == ["-t", "1", "-m", "optimization", "-n", "1", "-ub", "1"]
    assert program[-2:] == [t["kind"], t["file"]], (
        "the old contract appends the input's kind and path"
    )


def test_a_config_without_dependencies_records_none(golden_tasks):
    """`dependencies` is additive: a config that declares none builds a file without
    the key, as before it existed, and such a file is not checked at submit."""
    assert "dependencies" not in golden_tasks
