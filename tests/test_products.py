"""Declared products, ``build --extend`` and ``scut collect``.

One test per acceptance test in the feature request, plus the edges they rest
on.  The runs are real, against ``tests/fixtures/products/prog.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from scut import cli, clock, extend, host, products, wrap
from scut import config as config_mod
from scut import tasks as tasks_mod
from scut.submit import common, local

PROG = Path(__file__).parent / "fixtures" / "products" / "prog.py"
SRC = Path(__file__).parent.parent / "src"

HEAD = """
experiment_root = "${root}/experiments"

[input.cases]
arguments = ["case", "path|${root}/inputs/**/*.txt"]

[slurm]
experiment_name = "t"
partition = "p"
account = "a"

[resource_limits]
time_limit_minutes = 1
cpus = 1
mem_per_cpu = 100
"""


def program(name: str, mode: str, extra: str = "") -> str:
    return f"""
[program.{name}]
command = ["{sys.executable}", "{PROG}", "--mode", "{mode}", {extra}
           "--marker-dir", "${{root}}/markers", "${{input}}"]
products = ["out.txt"]
"""


def setup(tmp_path: Path, body: str, inputs=("a.txt", "b.txt")) -> Path:
    for rel in inputs:
        p = tmp_path / "inputs" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    cfg = tmp_path / "sweep.toml"
    cfg.write_text(HEAD + body)
    return cfg


def build(tmp_path: Path, cfg: Path, *extra: str) -> int:
    return cli.main(["build", str(cfg), f"-Droot={tmp_path}", *extra])


def tasks_json(tmp_path: Path) -> Path:
    return (tmp_path / "experiments" / "latest" / "tasks.json").resolve()


def tasks_of(path: Path) -> list[dict]:
    return json.loads(path.read_text())["tasks"]


def json_out(capsys, argv) -> tuple[int, dict]:
    capsys.readouterr()
    code = cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


def markers(tmp_path: Path) -> list[str]:
    d = tmp_path / "markers"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


# --------------------------------------------------------------------------
# 1. products
# --------------------------------------------------------------------------


def test_produced_is_decided_after_exit(tmp_path, capsys):
    cfg = setup(
        tmp_path,
        program("w", "write") + program("n", "nowrite") + program("h", "hang"),
        inputs=("a.txt",),
    )
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    local.run_local(tasks, jobs=3, until=clock.now() + timedelta(seconds=3))

    by_prog = {t["program"]: t for t in tasks_of(tasks)}
    got = [
        (by_prog[p]["status"], by_prog[p].get("interrupted", False), by_prog[p]["produced"])
        for p in ("w", "n", "h")
    ]
    assert got == [("done", False, True), ("done", False, False), ("pending", True, False)]
    # The killed one left its file, and still does not count.
    assert (Path(by_prog["h"]["run_dir"]) / "out.txt").exists()
    for t in by_prog.values():
        out = json.loads((Path(t["run_dir"]) / wrap.OUTCOME_FILE).read_text())
        assert set(out) >= {"exit_code", "signal", "products", "produced"}
    assert by_prog["w"]["products"] == ["out.txt"]

    _, status = json_out(capsys, ["status", str(tasks), "--json"])
    assert status["counts"] == {"done": 2, "pending": 1}
    assert status["produced"] == 1


def test_wrapper_clears_a_stale_outcome_and_product(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / wrap.OUTCOME_FILE).write_text('{"produced": true}')
    (run_dir / "out.txt").write_text("from an earlier, killed run")
    code = wrap.main(["run", "--run-dir", str(run_dir), "--product", "out.txt", "--", "true"])
    assert code == 0
    out = products.read_outcome(run_dir)
    assert out is not None
    assert out["produced"] is False
    assert out["products"] == {"out.txt": None}
    assert not (run_dir / "out.txt").exists()


def test_empty_product_does_not_count(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    wrap.main(
        [
            "run",
            "--run-dir",
            str(run_dir),
            "--product",
            "out.txt",
            "--",
            "touch",
            str(run_dir / "out.txt"),
        ]
    )
    out = products.read_outcome(run_dir)
    assert out is not None
    assert out["produced"] is False


def test_reconcile_settles_submitted_tasks_from_their_outcome(tmp_path):
    done, killed, queued = (tmp_path / n for n in ("done", "killed", "queued"))
    for d in (done, killed, queued):
        d.mkdir()
    (done / "out.txt").write_text("ok")
    wrap.write_outcome(done, 0, None, ["out.txt"])
    wrap.write_outcome(killed, 143, 15, ["out.txt"])
    data: Any = {  # a partial record: only what reconcile reads
        "tasks": [
            {"status": "submitted", "run_dir": str(d), "products": ["out.txt"]}
            for d in (done, killed, queued)
        ]
    }
    assert products.reconcile(data)
    got = [(t["status"], t.get("produced")) for t in data["tasks"]]
    assert got == [("done", True), ("failed", False), ("submitted", None)]


# --------------------------------------------------------------------------
# 2-3. extend
# --------------------------------------------------------------------------


def test_extend_appends_only_the_new_input(tmp_path, capsys):
    cfg = setup(tmp_path, program("w", "write"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    local.run_local(tasks)
    before = tasks_of(tasks)
    assert [t["status"] for t in before] == ["done", "done"]

    (tmp_path / "inputs" / "c.txt").write_text("x")
    code, out = json_out(
        capsys, ["build", str(cfg), f"-Droot={tmp_path}", "--extend", str(tasks), "--json"]
    )
    assert code == 0
    assert out["added"] == 1
    assert out["total"] == 3
    after = tasks_of(tasks)
    assert after[:2] == before, "existing tasks must be untouched"
    assert after[2]["status"] == "pending"
    assert after[2]["file"].endswith("c.txt")
    assert tasks_json(tmp_path) == tasks, "the campaign keeps its number"

    local.run_local(tasks)
    assert [m.split("+")[0] for m in markers(tmp_path)] == ["a", "b", "c"]
    assert [t["started_at"] for t in tasks_of(tasks)[:2]] == [t["started_at"] for t in before]
    [entry] = json.loads(tasks.read_text())["extensions"]
    assert entry["added"] == 1
    assert entry["config_sha256"]


# The refusals themselves, on `plan_extension` directly: a config dict and a
# campaign dict, no CLI, no lock, no tasks.json.


def campaign(tmp_path: Path, **over) -> tuple[dict, dict, Path]:
    """-> (cfg, the campaign data it builds, its version dir).  `over`
    replaces top-level config keys, for the config the *original* was built from."""
    root = tmp_path.resolve() / "experiments"
    for name in ("a.txt", "b.txt", "c.txt"):
        f = tmp_path / "inputs" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x")
    cfg = {
        "experiment_root": str(root),
        "input": {"cases": {"arguments": ["case", f"path|{tmp_path}/inputs/[ab].txt"]}},
        "program": {"w": {"command": ["prog", "${input}"], "products": ["out.txt"]}},
        "factors": {"arm": ["x"]},
        "slurm": {"partition": "p"},
        "resource_limits": {"cpus": 1},
        **over,
    }
    version_dir = root / "1"
    built, per_instance = tasks_mod.build_tasks(
        config_mod.validate(cfg, "sweep.toml"), version_dir / "experiments"
    )
    data = {
        "tasks": built,
        "slurm": cfg["slurm"],
        "resource_limits": cfg["resource_limits"],
        "factors": cfg["factors"],
        "variants_per_instance": per_instance,
    }
    return cfg, data, version_dir


def plan(data, cfg: dict, version_dir: Path, **kw) -> extend.Extension:
    """`extend.plan_extension` on a raw config dict, validated as `build` would."""
    return extend.plan_extension(data, config_mod.validate(cfg, "sweep.toml"), version_dir, **kw)


def widened(cfg: dict) -> dict:
    """The same config with the input glob widened from [ab] to every file."""
    return {
        **cfg,
        "input": {
            "cases": {
                "arguments": ["case", cfg["input"]["cases"]["arguments"][1].replace("[ab]", "*")]
            }
        },
    }


def test_plan_extension_adds_the_inputs_a_widened_glob_finds(tmp_path):
    cfg, data, vdir = campaign(tmp_path)
    ext = plan(data, widened(cfg), vdir)
    assert [t["id"] for t in ext.added] == ["w/arm=x/cases/c"]
    assert ext.new_arms == 0
    assert ext.variants_per_instance == 1


def test_plan_extension_with_nothing_new_adds_nothing(tmp_path):
    cfg, data, vdir = campaign(tmp_path)
    assert plan(data, cfg, vdir).added == []


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (
            lambda c: {
                **c,
                "program": {"w": {"command": ["other", "${input}"], "products": ["out.txt"]}},
            },
            "command",
        ),
        (
            lambda c: {
                **c,
                "program": {"w": {"command": ["prog", "${input}"], "products": ["model.fzn"]}},
            },
            "products",
        ),
        (
            lambda c: {
                **c,
                "program": {
                    "w": {
                        "command": ["prog", "${input}"],
                        "products": ["out.txt"],
                        "parser": "p.py",
                    }
                },
            },
            "parser",
        ),
    ],
)
def test_plan_extension_refuses_a_changed_task(tmp_path, change, field):
    cfg, data, vdir = campaign(tmp_path)
    with pytest.raises(extend.ExtendRefused) as e:
        plan(data, change(widened(cfg)), vdir)
    assert f"task w/arm=x/cases/a changed its {field}" in e.value.message


def test_plan_extension_refuses_a_removed_input(tmp_path):
    cfg, data, vdir = campaign(tmp_path)
    (tmp_path / "inputs" / "b.txt").unlink()
    with pytest.raises(extend.ExtendRefused, match=r"w/arm=x/cases/b .* not in the rebuilt"):
        plan(data, cfg, vdir)


@pytest.mark.parametrize("key", ["slurm", "resource_limits"])
def test_plan_extension_refuses_changed_scheduling(tmp_path, key):
    cfg, data, vdir = campaign(tmp_path)
    with pytest.raises(extend.ExtendRefused, match=rf"\[{key}\] differs"):
        plan(data, {**cfg, key: {"other": 1}}, vdir)


def test_plan_extension_refuses_another_experiment_root(tmp_path):
    cfg, data, vdir = campaign(tmp_path)
    with pytest.raises(extend.ExtendRefused, match="experiment_root"):
        plan(data, {**cfg, "experiment_root": str(tmp_path / "elsewhere")}, vdir)


@pytest.mark.parametrize(
    "more",
    [
        {"factors": {"arm": ["x", "y"]}},  # a new level
        {
            "program": {
                "w": {"command": ["prog", "${input}"], "products": ["out.txt"]},
                "v": {"command": ["prog2", "${input}"]},
            }
        },  # a new program
    ],
)
def test_plan_extension_refuses_new_arms_unless_allowed(tmp_path, more):
    cfg, data, vdir = campaign(tmp_path)
    grown = {**widened(cfg), **more}
    with pytest.raises(extend.ExtendRefused, match="new arms") as e:
        plan(data, grown, vdir)
    assert "--allow-new-arms" in (e.value.remedy or "")

    ext = plan(data, grown, vdir, allow_new_arms=True)
    # Two old inputs gain one arm each; the new input c brings both of its own.
    assert ext.new_arms == 2
    assert len(ext.added) == 4
    assert ext.variants_per_instance == 2
    assert [t["file"].rsplit("/", 1)[1] for t in ext.added] == [
        "a.txt",
        "b.txt",
        "c.txt",
        "c.txt",
    ], "appended in instance-major order"


def test_extend_refuses_a_locked_campaign(tmp_path):
    cfg = setup(tmp_path, program("w", "write"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    before = tasks.read_text()
    loaded = config_mod.load(cfg, [f"root={tmp_path}"])
    with common.task_lock(tasks) as held:
        assert held
        with pytest.raises(extend.ExtendRefused, match="locked"):
            extend.extend(tasks, loaded.config, loaded.variables, cfg)
    assert tasks.read_text() == before


# Through the CLI once: the refusal as JSON, the override, and the log.


def test_extend_refuses_new_arms_unless_allowed(tmp_path, capsys):
    cfg = setup(tmp_path, '[factors]\narm = ["x"]\n' + program("w", "write"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    cfg.write_text(HEAD + '[factors]\narm = ["x", "y"]\n' + program("w", "write"))
    argv = ["build", str(cfg), f"-Droot={tmp_path}", "--extend", str(tasks), "--json"]

    code, out = json_out(capsys, argv)
    assert code == 1
    assert set(out) == {"error", "remedy"}
    assert "new arms" in out["error"]
    assert "--allow-new-arms" in out["remedy"]
    assert "extensions" not in json.loads(tasks.read_text())

    code, out = json_out(capsys, [*argv, "--allow-new-arms"])
    assert code == 0
    assert out["added"] == 2
    data = json.loads(tasks.read_text())
    [entry] = data["extensions"]
    assert entry["allow_new_arms"]
    assert entry["new_arms"] == 2
    assert data["variants_per_instance"] == 2


# --------------------------------------------------------------------------
# 4-5. collect
# --------------------------------------------------------------------------


@pytest.mark.skipif(
    host.has_slurm(),
    reason="`scut submit --local` in a subprocess, which is refused on a Slurm host",
)
def test_collect_is_safe_while_running_and_idempotent(tmp_path, capsys):
    gate = tmp_path / "gate"
    content = tmp_path / "content.txt"
    content.write_text("v1\n")
    extra = f'"--content", "{content}", "--gate", "{gate}",'
    # `a` writes and exits; `b` writes and then waits at the gate.
    cfg = setup(tmp_path, program("w", "gate", extra))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    data = json.loads(tasks.read_text())
    data["tasks"][0]["command"] = [
        a for a in data["tasks"][0]["command"] if a not in ("--gate", str(gate))
    ]
    tasks.write_text(json.dumps(data))
    corpus = tmp_path / "corpus"
    collect = ["collect", str(tasks), "--into", str(corpus), "--suffix", ".out", "--json"]

    proc = subprocess.Popen(
        [sys.executable, "-m", "scut.cli", "submit", "--local", str(tasks), "--jobs", "2"],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        run_b = Path(tasks_of(tasks)[1]["run_dir"])
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not (
            tasks_of(tasks)[0]["status"] == "done" and (run_b / "out.txt").exists()
        ):
            time.sleep(0.05)

        code, out = json_out(capsys, collect)
        assert code == 0
        assert (out["collected"], out["skipped"]) == (1, 0)
        assert [n["id"] for n in out["not_produced"]] == ["w/cases/b"]
        assert not (corpus / "cases" / "b.out").exists()
    finally:
        gate.touch()
        proc.wait(timeout=20)

    code, out = json_out(capsys, collect)
    assert (out["collected"], out["skipped"], out["not_produced"]) == (1, 1, [])
    assert (corpus / "cases" / "a.out").read_text() == "v1\n"
    assert (corpus / "cases" / "a.out").samefile(Path(tasks_of(tasks)[0]["run_dir"]) / "out.txt")

    # A forced rerun that changes a product someone may have consumed.
    content.write_text("v2\n")
    data = json.loads(tasks.read_text())
    data["tasks"][0]["status"] = "pending"
    tasks.write_text(json.dumps(data))
    local.run_local(tasks)
    assert (corpus / "cases" / "a.out").read_text() == "v1\n", (
        "the rerun must not rewrite the hard-linked collected file"
    )

    code, out = json_out(capsys, collect)
    assert code == 1
    assert "--replace" in out["remedy"]
    code, out = json_out(capsys, [*collect, "--replace"])
    assert code == 0
    assert out["collected"] == 1
    assert (corpus / "cases" / "a.out").read_text() == "v2\n"


def test_collect_names_same_stem_inputs_apart(tmp_path, capsys):
    cfg = setup(tmp_path, program("w", "write"), inputs=("a/PSP7.txt", "b/PSP7.txt"))
    assert build(tmp_path, cfg) == 0
    tasks = tasks_json(tmp_path)
    local.run_local(tasks)
    corpus = tmp_path / "corpus"
    code, out = json_out(
        capsys,
        [
            "collect",
            str(tasks),
            "--into",
            str(corpus),
            "--suffix",
            ".fzn",
            "--link",
            "copy",
            "--json",
        ],
    )
    assert code == 0
    assert out["collected"] == 2
    got = sorted(str(p.relative_to(corpus)) for p in corpus.rglob("*.fzn"))
    assert got == ["cases/a/PSP7.fzn", "cases/b/PSP7.fzn"]


# One task at a time, on `plan_task` directly: a run dir, an outcome, a target.


def produced_task(tmp_path: Path, content: str = "v1") -> Any:  # a partial Task
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    (run_dir / "out.txt").write_text(content)
    wrap.write_outcome(run_dir, 0, None, ["out.txt"])
    return {
        "id": "w/cases/a",
        "file": "a.txt",
        "status": "done",
        "exit_code": 0,
        "run_dir": str(run_dir),
        "products": ["out.txt"],
        "produced": True,
    }


def test_plan_task_places_a_produced_product(tmp_path):
    t = produced_task(tmp_path)
    step = products.plan_task(t, "out.txt", tmp_path / "corpus" / "a")
    assert step.action == "place"
    assert step.src == tmp_path / "run" / "out.txt"
    assert not (tmp_path / "corpus").exists(), "planning must touch nothing"


@pytest.mark.parametrize(
    "spoil",
    [
        lambda t: t.update(produced=False),  # tasks.json says no
        lambda t: (Path(t["run_dir"]) / wrap.OUTCOME_FILE).unlink(),  # rerun in flight
        lambda t: wrap.write_outcome(Path(t["run_dir"]), 0, 15, ["out.txt"]),  # signalled
    ],
    ids=["unproduced", "in-flight", "signalled"],
)
def test_plan_task_skips_what_was_not_produced(tmp_path, spoil):
    t = produced_task(tmp_path)
    spoil(t)
    step = products.plan_task(t, "out.txt", tmp_path / "a")
    assert step.action == "not_produced"
    assert step.target is None


def test_plan_task_leaves_a_product_changed_since_its_outcome(tmp_path):
    t = produced_task(tmp_path)
    (Path(t["run_dir"]) / "out.txt").write_text("edited after exit")
    assert products.plan_task(t, "out.txt", tmp_path / "a").action == "changed"


@pytest.mark.parametrize(
    "same",
    [
        os.link,  # the same inode
        lambda src, target: target.write_text(src.read_text()),  # the same content
    ],
    ids=["hardlink", "copy"],
)
def test_plan_task_skips_a_target_that_already_holds_it(tmp_path, same):
    t = produced_task(tmp_path)
    target = tmp_path / "a"
    same(Path(t["run_dir"]) / "out.txt", target)
    assert products.plan_task(t, "out.txt", target).action == "skip"


def test_plan_task_refuses_to_overwrite_different_content(tmp_path):
    t = produced_task(tmp_path)
    target = tmp_path / "a"
    target.write_text("what someone already consumed")
    with pytest.raises(products.CollectRefused) as e:
        products.plan_task(t, "out.txt", target)
    assert "--replace" in (e.value.remedy or "")
    assert products.plan_task(t, "out.txt", target, replace=True).action == "place"
    assert target.read_text() == "what someone already consumed"


def test_prepare_collection_picks_or_refuses_the_product(tmp_path):
    tasks = tmp_path / "tasks.json"

    def campaign_with(*declared):
        tasks.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": f"p{i}/cases/a",
                            "program": f"p{i}",
                            "factors": {},
                            "status": "done",
                            "run_dir": str(tmp_path),
                            "products": [d],
                        }
                        for i, d in enumerate(declared)
                    ]
                }
            )
        )

    campaign_with("out.txt")
    c = products.prepare_collection(tasks)
    assert c.product == "out.txt"
    assert len(c.tasks) == 1

    campaign_with("out.txt", "model.fzn")
    with pytest.raises(products.CollectRefused, match="declares 2 products"):
        products.prepare_collection(tasks)
    c = products.prepare_collection(tasks, "model.fzn")
    assert [t["id"] for t in c.tasks] == ["p1/cases/a"]
    # Two programs in the campaign, so the program stays in the name.
    assert c.names["p1/cases/a"] == "p1/cases/a"
    with pytest.raises(products.CollectRefused, match="declares product 'nope'"):
        products.prepare_collection(tasks, "nope")


def test_run_names_keep_program_and_variant_when_they_distinguish():
    ts: Any = [
        {"id": f"{p}/arm={a}/cases/i", "program": p, "factors": {"arm": a}}
        for p in ("p", "q")
        for a in ("x", "y")
    ]
    assert sorted(products.run_names(ts).values()) == [
        "p/arm=x/cases/i",
        "p/arm=y/cases/i",
        "q/arm=x/cases/i",
        "q/arm=y/cases/i",
    ]
    one: Any = [{"id": "p/arm=x/cases/i", "program": "p", "factors": {"arm": "x"}}]
    assert products.run_names(one) == {"p/arm=x/cases/i": "cases/i"}


# --------------------------------------------------------------------------
# A campaign copied to another machine
# --------------------------------------------------------------------------


def test_a_moved_campaign_stays_readable(tmp_path, capsys):
    """Run at one site, analysed at another: the campaign directory is copied
    over and the original is gone. status, collect and nodes --sacct-file
    must still read it, though tasks.json records the original's paths."""
    import shutil

    there = tmp_path / "there"
    cfg = setup(there, program("w", "write"))
    assert build(there, cfg) == 0
    tasks = tasks_json(there)
    local.run_local(tasks)
    data = json.loads(tasks.read_text())
    for i, t in enumerate(data["tasks"]):  # as Slurm leaves them: settled by readers
        t["slurm_job_id"], t["status"] = f"77_{i}", "submitted"
        del t["produced"]
    tasks.write_text(json.dumps(data))

    here = tmp_path / "here" / "experiments"
    shutil.copytree(there / "experiments", here, symlinks=True)
    shutil.rmtree(there)
    moved = here / "latest" / "tasks.json"

    code, out = json_out(capsys, ["status", str(moved), "--json"])
    assert code == 0
    assert out["counts"] == {"done": 2}

    corpus = tmp_path / "corpus"
    code, out = json_out(capsys, ["collect", str(moved), "--into", str(corpus), "--json"])
    assert code == 0, out
    assert out["collected"] == 2
    assert sorted(p.name for p in (corpus / "cases").iterdir()) == ["a", "b"]

    sacct = tmp_path / "sacct.txt"
    sacct.write_text("77_0|n1|COMPLETED|00:00:01\n77_1|n2|COMPLETED|00:00:01\n")
    assert cli.main(["nodes", str(moved), "--sacct-file", str(sacct)]) == 0
    assert (moved.parent / "nodes.tsv").read_text().count("COMPLETED") == 2


# --------------------------------------------------------------------------
# reading outcomes several at a time
# --------------------------------------------------------------------------


def test_outcomes_are_read_several_at_a_time(monkeypatch):
    """On a cluster filesystem a read is mostly a wait for the metadata server,
    so they overlap: here no read can end until four are under way at once."""
    together = threading.Barrier(4, timeout=10)

    def overlapping(run_dir):
        together.wait()  # BrokenBarrierError, after 10 s, if reads come one by one
        return {"run": run_dir}

    monkeypatch.setattr(products, "read_outcome", overlapping)
    dirs = [f"r{i}" for i in range(8)]
    assert list(products.iter_outcomes(dirs, 4)) == [{"run": d} for d in dirs]


def test_one_reader_reads_on_this_thread(monkeypatch):
    threads: set[str] = set()
    monkeypatch.setattr(
        products, "read_outcome", lambda d: threads.add(threading.current_thread().name)
    )
    list(products.iter_outcomes(["a", "b", "c"], 1))
    assert threads == {threading.current_thread().name}


def test_a_reader_stopped_half_way_waits_only_for_the_reads_it_handed_out(monkeypatch):
    """Ctrl-C, or a job at its time limit, half way through a large campaign:
    only the few reads handed to the threads are made, not the thousands still
    to go (Python lets a pool finish its queue at exit)."""
    reads: list[str] = []
    monkeypatch.setattr(products, "read_outcome", reads.append)
    found = products.iter_outcomes([f"r{i}" for i in range(1000)], 2)
    next(found)
    found.close()
    assert len(reads) <= 5  # four handed out at the start, one more for the one taken
