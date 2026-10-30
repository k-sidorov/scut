"""`scut nodes`: which node each task ran on, from a saved sacct output."""

from __future__ import annotations

import json

from loguru import logger

from scut import nodes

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
        "task_id\tprogram\tvariant\tinstance\tslurm_job_id\tnode\tstate\telapsed",
        "p/s=1/a/i1\tp\ts=1\ti1\t100_0\tn1\tCOMPLETED\t00:01:00",
        "p/s=2/a/i1\tp\ts=2\ti1\t100_1\tn1\tCOMPLETED\t00:02:00",
        "p/s=1/a/i2\tp\ts=1\ti2\t100_2\tn2\tTIMEOUT\t00:10:00",
        "p/s=2/a/i2\tp\ts=2\ti2\t100_3\tn3\tCOMPLETED\t00:03:00",
        "p/s=1/a/i3\tp\ts=1\ti3\t100_4\t\t\t",
    ]
    assert any(m.startswith("co-located: 1/2 (50%)") for m in messages), messages
    assert any(m.startswith("1 task(s) had no sacct row") for m in messages), messages
