"""Did `scut abort` end the campaign's jobs, tell its tasks, and record it?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the jobs have
left the queue.  The campaign aborts itself (see sweep.toml): its second task
runs ``scut abort`` from inside its Slurm job once the first has started.  It
passes when:

- ``ABORTED.json`` exists and names the array of the tasks;
- no task is ``submitted`` or ``pending``: they are all ``aborted``;
- every task that started (its run dir has ``started``) was sent SIGTERM, not
  SIGKILL: its run dir has ``got-sigterm`` and its ``outcome.json`` exists;
- the aborting task's ``abort.log`` ends in ``scut abort exited 0``;
- with a sacct file, every job of the tasks' arrays is ``CANCELLED`` (and none ``TIMEOUT``, which
  would mean the abort came too late to show anything).

Not checked here, because a file cannot show it: that Slurm sent no mail for
the cancelled array.  Look at your mailbox: the array's cancellation should
bring none, where a plain ``scancel`` does.  Mail the check cannot see is
reported as "mail: look" in its output.

On master there is no ``scut abort``, so there is no ``ABORTED.json`` and the
tasks are still ``submitted``: the check fails.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def record_problems(campaign: Path, tasks: list) -> list:
    record_file = campaign / "ABORTED.json"
    if not record_file.exists():
        return ["no ABORTED.json"]
    arrays = {str(t["slurm_job_id"]).split("_")[0] for t in tasks}
    recorded = set(json.loads(record_file.read_text()).get("arrays", []))
    if recorded != arrays:
        return [f"ABORTED.json names arrays {sorted(recorded)}, not {sorted(arrays)}"]
    return []


def run_dir_problems(tasks: list) -> tuple:
    """-> (problems, how many tasks had started)"""
    problems, started = [], 0
    for t in tasks:
        run_dir = Path(t["run_dir"])
        if not (run_dir / "started").exists():
            continue
        started += 1
        if not (run_dir / "got-sigterm").exists():
            problems.append(f"{t['id']}: started, but never got SIGTERM")
        if not (run_dir / "outcome.json").exists():
            problems.append(f"{t['id']}: no outcome.json after the cancel")
    if started == 0:
        problems.append("no task had started when it was aborted: nothing was shown")
    return problems, started


def abort_log_problems(tasks: list) -> list:
    """The task that ran ``scut abort`` says how it went; without it, nothing was tried."""
    logs = [Path(t["run_dir"]) / "abort.log" for t in tasks if t["factors"]["n"] == 2]
    if not logs or not logs[0].exists():
        return ["the aborting task (n=2) never ran scut abort: no abort.log"]
    lines = logs[0].read_text().splitlines()
    if not lines or lines[-1] != "scut abort exited 0":
        return [f"abort.log: {' | '.join(lines)[-300:] or 'empty'}"]
    return []


def sacct_problems(sacct_file: Path, tasks: list) -> list:
    """The tasks' array jobs; the sacct file also holds the end-of-campaign hook's job."""
    arrays = {str(t["slurm_job_id"]).split("_")[0] for t in tasks}
    problems = []
    for line in sacct_file.read_text().splitlines()[1:]:
        job, state = line.split("|")[:2]
        if job.split("_")[0] not in arrays:
            continue
        if not state.startswith("CANCELLED"):
            problems.append(f"job {job} is {state}, not CANCELLED")
    return problems


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    tasks = json.loads((campaign / "tasks.json").read_text())["tasks"]
    problems = record_problems(campaign, tasks)
    statuses = sorted({t["status"] for t in tasks})
    if statuses != ["aborted"]:
        problems.append(f"task statuses are {statuses}, not all aborted")
    more, started = run_dir_problems(tasks)
    problems += more + abort_log_problems(tasks)
    if len(argv) > 2:
        problems += sacct_problems(Path(argv[2]), tasks)

    found = f"{len(tasks)} tasks {statuses}, {started} started; mail: look"
    if problems:
        print(f"FAIL: {'; '.join(problems)} ({found})")
        return 1
    print(f"OK: {found}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
