"""Does the end-of-campaign job notice a step Slurm ended OUT_OF_MEMORY under a task that exited 0?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has left
the queue.  The campaign is sweep.toml's: one task whose program starts a child
that outgrows the job's 200 MB, and survives the child's death (#100).  It
passes when:

- the task exited 0, which is what scut calls ``done``.  Read from its
  ``outcome.json``: under Slurm ``tasks.json`` still says ``submitted`` when the
  job has left the queue, since only ``scut submit`` and a local run write
  ``done`` into it.  And
- ``postprocess/1/slurm_steps.json`` was written from a ``sacct`` that answered
  (``"sacct": "ok"``), and
- it lists the task, with a step whose state is ``OUT_OF_MEMORY``.

It also prints what the record says of ``oom_kill_events`` (read from the
task's log, which is a convenience: it is not required).

Three ways not to pass, told apart in the line it prints:

- ``NOT REPRODUCED``: the premise is missing on this cluster.  Either the task
  did not exit 0 (for instance, Slurm killed the whole step, so there is no
  outcome and no claim to make), or the record says no step was ``OUT_OF_MEMORY``.  Nothing is
  wrong with scut; run the rehearsal where the bug was seen (Monash M3).
- ``NO RECORD``: there is no ``slurm_steps.json``.  This is what master prints:
  it does not look at job steps.  A local run prints it too (``scut submit
  --local``, which is as far as this can be tried without Slurm): its hook
  never asks Slurm.
- ``SACCT UNAVAILABLE``: the end-of-campaign job could not read ``sacct`` from
  its node, which this rehearsal also measures.

With a sacct file (``-X``: jobs only, no steps, so it cannot show the step) the
job's own state is added to the line, ``FAILED`` for the case of the issue.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    data = json.loads((campaign / "tasks.json").read_text())
    (task,) = data["tasks"]
    extra = ""
    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        extra = ", sacct job state " + ", ".join(r[1] for r in rows if len(r) > 1)

    outcome_file = Path(task["run_dir"]) / "outcome.json"
    outcome = json.loads(outcome_file.read_text()) if outcome_file.is_file() else {}
    if outcome.get("exit_code") != 0:
        print(f"NOT REPRODUCED: the task did not exit 0 (outcome: {outcome or 'none'}){extra}")
        return 1
    record_file = campaign / "postprocess" / "1" / "slurm_steps.json"
    if not record_file.is_file():
        print(f"NO RECORD: {record_file} does not exist; the job does not look at steps{extra}")
        return 1
    record = json.loads(record_file.read_text())
    if record["sacct"] != "ok":
        print(f"SACCT UNAVAILABLE: {record['sacct']}{extra}")
        return 1
    ours = [t for t in record["oom"] if t["task_id"] == task["id"]]
    states = ours[0]["slurm_step_states"] if ours else {}
    if "OUT_OF_MEMORY" not in states.values():
        checked = record["checked"]
        print(f"NOT REPRODUCED: Slurm ended no step OUT_OF_MEMORY ({checked} checked){extra}")
        return 1
    print(
        f"task done with step states {states}, oom_kill_events {ours[0]['oom_kill_events']}{extra}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
