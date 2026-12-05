"""The pi campaign's postprocess hook: one CSV row per task, on as many CPUs as it was given.

    python3 report.py <summary.json> <tasks.json> <results.csv>

scut runs it once every task has ended, as the [postprocess] command in
sweep.toml, and fills in the three paths (``${summary_json}``, ``${tasks_json}``,
``${postprocess_dir}/results.csv``).  It is a template for a report of your own:

- **What scut knows about each run comes from summary.json**: its exit code,
  the node it ran on, when it started and ended.  One file, read once, where
  opening every run's outcome.json would be one request per task to the
  cluster filesystem's metadata server.
- **What the program wrote is read in worker processes**, one per CPU the job
  was given (``cpus`` in [postprocess]); here, each run's result.json.  This is
  the part that grows with the campaign, and the part worth spreading out.
- **The CSV is written by this process alone**, row by row as the workers hand
  their rows back, in task order.  The csv module writes to one file object,
  and lines from several processes writing one file can interleave; so the
  workers compute rows and one writer writes them, in the order of tasks.json.

Stdlib only, Python 3.9+, as on a compute node: it runs under the node's
``python3``, with nothing of scut's installed.
"""

import csv
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

COLUMNS = ["id", "seed", "samples", "hits", "pi", "seconds", "node", "exit_code"]


def cpus_given() -> int:
    """The CPUs this job may use.  Slurm says how many it allotted; elsewhere
    (a local run), the CPUs this process may be scheduled on."""
    allotted = os.environ.get("SLURM_CPUS_PER_TASK")
    if allotted:
        return int(allotted)
    return len(os.sched_getaffinity(0))


def row(task: dict) -> dict:
    """One task's row, from its result.json.  Runs in a worker process, so it
    takes and returns plain values (they are pickled across)."""
    result_file = Path(task["run_dir"]) / "result.json"
    out = {"id": task["id"], "node": task["node"], "exit_code": task["exit_code"]}
    if task["exit_code"] == 0 and result_file.is_file():
        result = json.loads(result_file.read_text())
        out.update({k: result[k] for k in ("seed", "samples", "hits", "pi", "seconds")})
    return out


def main() -> int:
    summary_path, tasks_path, csv_path = (Path(a) for a in sys.argv[1:4])
    summary = json.loads(summary_path.read_text())["tasks"]
    tasks = []
    for t in json.loads(tasks_path.read_text())["tasks"]:
        outcome = (summary.get(t["id"]) or {}).get("outcome") or {}
        tasks.append(
            {
                "id": t["id"],
                "run_dir": t["run_dir"],
                "node": outcome.get("host", ""),
                "exit_code": outcome.get("exit_code"),
            }
        )

    workers = cpus_given()
    hits = samples = 0
    with csv_path.open("w", newline="") as fh, ProcessPoolExecutor(workers) as pool:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        # map() hands the rows back in task order; chunksize sends tasks to the
        # workers in batches, so that a large campaign is not one message each.
        for r in pool.map(row, tasks, chunksize=max(1, len(tasks) // (4 * workers))):
            writer.writerow(r)
            hits += r.get("hits", 0)
            samples += r.get("samples", 0)

    print(f"{len(tasks)} rows in {csv_path}, read on {workers} CPU(s)")
    if samples:
        print(f"pooled: pi ~ {4 * hits / samples:.5f} from {samples} points")
    return 0


if __name__ == "__main__":
    sys.exit(main())
