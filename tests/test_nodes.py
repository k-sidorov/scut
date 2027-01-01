"""`scut nodes`: which node each task ran on, from a saved sacct output."""

from __future__ import annotations

import json
import subprocess

import pytest
from loguru import logger

from scut import cli, host, nodes
from scut.doctor.queries import SINFO_QUERY

# Two inputs, two arms each: i1's arms shared a node, i2's split.  The job-step
# rows (.batch, .extern) repeat the node and must not override the task's State.
SACCT = """\
100_0|n1|COMPLETED|00:01:00
100_0.batch|n1|CANCELLED|00:01:00
100_0.extern|n1|COMPLETED|00:01:00
100_1|n1|COMPLETED|00:02:00
100_2|n2|TIMEOUT|00:10:00
100_3|n3|COMPLETED|00:03:00
"""


def task(task_id, job_id, factors):
    return {"id": task_id, "program": "p", "factors": factors, "slurm_job_id": job_id}


def test_records_each_tasks_node_and_counts_co_located_inputs(tmp_path):
    tasks = [
        task("p/s=1/a/i1", "100_0", {"s": 1}),
        task("p/s=2/a/i1", "100_1", {"s": 2}),
        task("p/s=1/a/i2", "100_2", {"s": 1}),
        task("p/s=2/a/i2", "100_3", {"s": 2}),
        task("p/s=1/a/i3", "100_4", {"s": 1}),  # no sacct row: still pending
        task("p/s=2/a/i3", None, {"s": 2}),  # never submitted: left out
    ]
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps({"tasks": tasks}))
    sacct = tmp_path / "sacct.txt"
    sacct.write_text(SACCT)

    messages: list[str] = []
    sink = logger.add(messages.append, format="{message}")
    try:
        assert nodes.collect(tasks_path, sacct_file=sacct) == 0
    finally:
        logger.remove(sink)

    assert (tmp_path / "nodes.tsv").read_text().splitlines() == [
        "task_id\tprogram\tvariant\tinstance\tslurm_job_id\tnode\tstate\telapsed\tfeatures",
        "p/s=1/a/i1\tp\ts=1\ta/i1\t100_0\tn1\tCOMPLETED\t00:01:00\t",
        "p/s=2/a/i1\tp\ts=2\ta/i1\t100_1\tn1\tCOMPLETED\t00:02:00\t",
        "p/s=1/a/i2\tp\ts=1\ta/i2\t100_2\tn2\tTIMEOUT\t00:10:00\t",
        "p/s=2/a/i2\tp\ts=2\ta/i2\t100_3\tn3\tCOMPLETED\t00:03:00\t",
        "p/s=1/a/i3\tp\ts=1\ta/i3\t100_4\t\t\t\t",
    ]
    assert any(m.startswith("co-located: 1/2 (50%)") for m in messages), messages
    assert any(m.startswith("1 task(s) had no sacct row") for m in messages), messages


def _instances(tmp_path, tasks, sacct_text):
    """The `instance` column of nodes.tsv, and what collect logged."""
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps({"tasks": tasks}))
    sacct = tmp_path / "sacct.txt"
    sacct.write_text(sacct_text)
    messages: list[str] = []
    sink = logger.add(messages.append, format="{message}")
    try:
        assert nodes.collect(tasks_path, sacct_file=sacct) == 0
    finally:
        logger.remove(sink)
    lines = (tmp_path / "nodes.tsv").read_text().splitlines()
    return [line.split("\t")[3] for line in lines[1:]], messages


def test_an_instance_is_everything_after_the_variant_nested_names_included(tmp_path):
    # A name is the glob-relative path, so it has directories of its own.
    tasks = [
        task("p/s=1/corpus/2025/a/b/c.fzn", "100_0", {"s": 1}),
        task("p/s=2/corpus/2025/a/b/c.fzn", "100_1", {"s": 2}),
    ]
    instances, _ = _instances(tmp_path, tasks, "100_0|n1|COMPLETED|00:01:00\n")
    assert instances == ["corpus/2025/a/b/c.fzn"] * 2


def test_an_instance_without_factors_has_no_variant_to_skip(tmp_path):
    # The slug is empty, so the id is <program>/<input>/<name>: dropping a
    # fixed number of segments would eat the input name.
    tasks = [
        task("p/corpus/a/c.fzn", "100_0", {}),
        task("q/corpus/a/c.fzn", "100_1", {}),
    ]
    tasks[1]["program"] = "q"
    instances, messages = _instances(
        tmp_path, tasks, "100_0|n1|COMPLETED|00:01:00\n100_1|n1|COMPLETED|00:01:00\n"
    )
    assert instances == ["corpus/a/c.fzn"] * 2
    # Two programs on one input are two arms of one instance.
    assert any(m.startswith("co-located: 1/1") for m in messages), messages


def test_instances_that_share_a_basename_are_counted_apart(tmp_path):
    tasks = [
        task("p/s=1/c/x/received.fzn", "100_0", {"s": 1}),
        task("p/s=2/c/x/received.fzn", "100_1", {"s": 2}),
        task("p/s=1/c/y/received.fzn", "100_2", {"s": 1}),
        task("p/s=2/c/y/received.fzn", "100_3", {"s": 2}),
    ]
    sacct = (
        "100_0|n1|COMPLETED|00:01:00\n100_1|n1|COMPLETED|00:01:00\n"
        "100_2|n2|COMPLETED|00:01:00\n100_3|n3|COMPLETED|00:01:00\n"
    )
    instances, messages = _instances(tmp_path, tasks, sacct)
    assert instances == ["c/x/received.fzn"] * 2 + ["c/y/received.fzn"] * 2
    # x's arms shared a node, y's did not; one merged "received.fzn" would say 1/1 or 0/1.
    assert any(m.startswith("co-located: 1/2 (50%)") for m in messages), messages


# sinfo -N lists a node once per partition it is in.
SINFO = """\
n1|comp*|7-00:00:00|amd,EPYC9534
n1|short|30:00|amd,EPYC9534
n2|comp*|7-00:00:00|cascadelake,intel
n3|comp*|7-00:00:00|amd,EPYC9534
"""


def _campaign(tmp_path):
    tasks = [
        task("p/s=1/a/i1", "100_0", {"s": 1}),
        task("p/s=2/a/i1", "100_1", {"s": 2}),
        task("p/s=1/a/i2", "100_2", {"s": 1}),
        task("p/s=2/a/i2", "100_3", {"s": 2}),
    ]
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps({"tasks": tasks}))
    return tasks_path


def _features(tasks_path) -> list[str]:
    lines = (tasks_path.parent / "nodes.tsv").read_text().splitlines()
    assert lines[0].split("\t")[-1] == "features"
    return [line.split("\t")[-1] for line in lines[1:]]


def test_features_come_from_one_sinfo_call_on_a_live_report(tmp_path, monkeypatch):
    """i2's arms ran on an Intel and an AMD node: the report must show it."""
    tasks_path = _campaign(tmp_path)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv[0])
        if argv[0] == "sinfo":  # the listing scut doctor reads, not one of its own
            assert argv == SINFO_QUERY
        out = SACCT if argv[0] == "sacct" else SINFO
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setattr("scut.nodes.subprocess.run", fake_run)
    messages: list[str] = []
    sink = logger.add(messages.append, format="{message}")
    try:
        assert nodes.collect(tasks_path) == 0
    finally:
        logger.remove(sink)
    assert calls == ["sacct", "sinfo"]
    assert _features(tasks_path) == [
        "amd,EPYC9534",
        "amd,EPYC9534",
        "cascadelake,intel",
        "amd,EPYC9534",
    ]
    assert any("2 different node feature sets" in m for m in messages), messages
    assert any("1 input(s) ran arms on different ones" in m for m in messages), messages


def test_a_saved_sacct_gets_features_only_from_a_saved_sinfo(tmp_path, monkeypatch):
    """A saved sacct may be another cluster's: this machine's sinfo would
    attach the wrong nodes' features, so it is not asked."""
    tasks_path = _campaign(tmp_path)
    (tmp_path / "sacct.txt").write_text(SACCT)
    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setattr("scut.nodes.subprocess.run", lambda *a, **k: pytest.fail("ran sinfo"))
    assert cli.main(["nodes", str(tasks_path), "--sacct-file", str(tmp_path / "sacct.txt")]) == 0
    assert _features(tasks_path) == ["", "", "", ""]

    (tmp_path / "sinfo.txt").write_text(SINFO)
    argv = ["nodes", str(tasks_path), "--sacct-file", str(tmp_path / "sacct.txt")]
    assert cli.main([*argv, "--sinfo-file", str(tmp_path / "sinfo.txt")]) == 0
    assert _features(tasks_path)[2] == "cascadelake,intel"


def test_a_failing_sinfo_leaves_features_empty_and_the_report_written(tmp_path, monkeypatch):
    tasks_path = _campaign(tmp_path)

    def fake_run(argv, **kwargs):
        if argv[0] == "sinfo":
            return subprocess.CompletedProcess(argv, 1, "", "slurm_load_node error\n")
        return subprocess.CompletedProcess(argv, 0, SACCT, "")

    monkeypatch.setattr(host, "has_slurm", lambda: True)
    monkeypatch.setattr("scut.nodes.subprocess.run", fake_run)
    assert cli.main(["nodes", str(tasks_path)]) == 0
    assert _features(tasks_path) == ["", "", "", ""]


def test_a_gpu_campaigns_report_names_each_tasks_gpu(tmp_path):
    run_dir = tmp_path / "experiments" / "p" / "a"
    run_dir.mkdir(parents=True)
    (run_dir / "outcome.json").write_text(
        json.dumps({"exit_code": 0, "gpus": [{"name": "A100", "uuid": "GPU-c63f"}]})
    )
    task = {"id": "p/a", "program": "p", "factors": {}, "slurm_job_id": "7_0"}
    tasks = tmp_path / "tasks.json"
    tasks.write_text(
        json.dumps({"tasks": [{**task, "run_dir": str(run_dir)}], "resource_limits": {"gpus": 1}})
    )
    sacct = tmp_path / "sacct.txt"
    sacct.write_text("7_0|gpu012|COMPLETED|00:01:00\n")
    assert nodes.collect(tasks, sacct_file=sacct) == 0
    header, row = (tmp_path / "nodes.tsv").read_text().splitlines()
    assert header.split("\t")[-2:] == ["gpu", "gpu_uuid"]
    assert row.split("\t")[-2:] == ["A100", "GPU-c63f"]
