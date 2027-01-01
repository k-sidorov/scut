"""Did each task get a GPU, one at a time, and the end job a CPU node?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once every job has left
the queue.  It passes when:

- each of the three runs has an ``outcome.json``, and its ``stdout`` lists
  exactly one GPU, the one its ``outcome.json`` records;
- tasks 1 and 2 exited 0, and task 3, which outlasts the time limit, records
  ``signal`` 15;
- no two runs overlapped, although they are in two arrays: ``max_running = 1``
  holds within an array by ``%1`` and across them by ``--dependency=afterany``;
- the postprocess job ran in the partition ``[postprocess]`` names, with
  ``CUDA_VISIBLE_DEVICES`` unset;
- with a sacct file, the tasks' jobs are ``COMPLETED``, ``COMPLETED``,
  ``TIMEOUT``.

On master ``[postprocess]`` has no ``partition`` key, so the config is refused at
build.

Slurm only: locally there is no time limit and no partition, so ``rehearse
local`` shows that the campaign runs and fails here on both.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def run_problems(position: int, run_dir: Path) -> tuple[list[str], tuple[int, int] | None]:
    """One task's problems, and when it ran."""
    if not (run_dir / "outcome.json").is_file():
        return [f"task {position}: no outcome.json"], None
    outcome = json.loads((run_dir / "outcome.json").read_text())
    problems = []
    gpus = [
        line for line in (run_dir / "stdout").read_text().splitlines() if line.startswith("GPU ")
    ]
    if len(gpus) != 1:
        problems.append(f"task {position}: saw {len(gpus)} GPUs, wanted 1")
    recorded = [g.get("uuid", "") for g in outcome.get("gpus") or []]
    if len(recorded) != 1 or not any(recorded[0] in line for line in gpus):
        problems.append(f"task {position}: outcome.json records {recorded}, not the GPU it saw")
    if position == 3:
        if outcome.get("signal") != 15:
            problems.append(f"task 3: signal {outcome.get('signal')}, wanted 15 at the limit")
    elif outcome.get("exit_code") != 0:
        problems.append(f"task {position}: exit code {outcome.get('exit_code')}")
    return problems, (outcome["started_at_us"], outcome["finished_at_us"])


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    data = json.loads((campaign / "tasks.json").read_text())
    problems: list[str] = []
    spans = []
    for position, task in enumerate(data["tasks"], 1):
        more, span = run_problems(position, Path(task["run_dir"]))
        problems += more
        if span:
            spans.append(span)
    spans.sort()
    # Not itertools.pairwise: the floor is Python 3.9.
    if any(spans[i][0] < spans[i - 1][1] for i in range(1, len(spans))):
        problems.append("two runs overlapped, although max_running is 1")

    hook = campaign / "postprocess" / "latest"
    found = {
        name: (hook / name).read_text().strip() if (hook / name).is_file() else "nothing"
        for name in ("partition.txt", "gpus.txt")
    }
    wanted = data["postprocess"]["partition"]
    if found["partition.txt"] != wanted:
        problems.append(f"the end job ran in {found['partition.txt']}, wanted {wanted}")
    if found["gpus.txt"] != "unset":
        problems.append(f"the end job was given GPU(s): {found['gpus.txt']}")

    if len(argv) > 2:
        lines = Path(argv[2]).read_text().splitlines()
        columns = {name: i for i, name in enumerate(lines[0].split("|"))}
        states = {
            row[columns["JobID"]]: row[columns["State"]]
            for row in (line.split("|") for line in lines[1:] if line)
        }
        for position, task in enumerate(data["tasks"], 1):
            want = "TIMEOUT" if position == 3 else "COMPLETED"
            state = states.get(str(task.get("slurm_job_id")), "missing")
            if not state.startswith(want):
                problems.append(f"job {task.get('slurm_job_id')} is {state}, wanted {want}")

    print(
        f"{len(spans)} run(s) with an outcome; the end job ran in {found['partition.txt']} "
        f"with GPUs {found['gpus.txt']}"
    )
    for problem in problems:
        print(f"PROBLEM: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
