"""Did the run go on to its time limit, and write its outcome there?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has
left the queue.  It passes when:

- the run has an ``outcome.json`` with ``signal`` 15: Slurm's SIGTERM at the
  limit reached it, and the wrapper had time to write its record;
- its program started with SIGUSR2 not ignored (its first line of ``stdout``,
  ``SigIgn``, has bit 12 clear): the batch shell's ``trap '' USR2`` did not
  reach the job step;
- the batch script asked for ``--signal=B:USR2@90``, and no submitit log in
  ``slurmlogs/`` mentions SIGUSR2;
- with a sacct file, the job is ``TIMEOUT``, and ran at least its time limit
  (``Elapsed``).

On master, the run has no ``outcome.json``: it ends 90 to 150 s before the
limit, ``FAILED``, with "Caught signal SIGUSR2" and "Job not requeued
because: timed-out and not checkpointable" in its submitit log (#59).
That was measured before #68; with it, submitit's handler still raises in
`run_one` and ends the job step, so no SIGTERM is passed on, and the wrapper
is expected to be killed with the step, unrecorded.  Should it write an
``outcome.json`` all the same, ``FAILED`` and the short ``Elapsed`` still
fail the check.

A run that is told by SIGTERM but not at the limit (by ``scancel``, or a
SIGTERM to the process srun started) ends ``CANCELLED`` or ``FAILED``, with
an ``outcome.json``, in seconds: #68's rehearsal, DelftBlue, 2026-11-11.  So
``TIMEOUT`` and ``Elapsed`` are what say the signal came at the limit.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SIGUSR2_BIT = 1 << (12 - 1)  # SigIgn's bit for signal 12


def seconds(elapsed: str) -> int:
    """sacct's ``Elapsed``, ``[D-][HH:]MM:SS``, in seconds."""
    days, _, clock = elapsed.rpartition("-")
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return total + int(days or 0) * 86400


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    tasks_file = json.loads((campaign / "tasks.json").read_text())
    [task] = tasks_file["tasks"]
    limit_s = 60 * tasks_file["resource_limits"]["time_limit_minutes"]
    run_dir = Path(task["run_dir"])
    problems = []
    found = []

    outcome_path = run_dir / "outcome.json"
    if outcome_path.is_file():
        signal = json.loads(outcome_path.read_text()).get("signal")
        found.append(f"outcome, signal {signal}")
        if signal != 15:
            problems.append("the run was not ended by SIGTERM")
    else:
        found.append("no outcome.json")
        problems.append("no outcome.json")

    stdout = (run_dir / "stdout").read_text() if (run_dir / "stdout").is_file() else ""
    sigign = next(
        (line.split()[1] for line in stdout.splitlines() if line.startswith("SigIgn")), None
    )
    if sigign is None:
        problems.append("no SigIgn line in stdout")
    elif int(sigign, 16) & SIGUSR2_BIT:
        problems.append(f"the program started with SIGUSR2 ignored (SigIgn {sigign})")

    logs = campaign / "slurmlogs"
    scripts = sorted(logs.glob("*_submission.sh"))
    if not any("--signal=B:USR2@90" in s.read_text() for s in scripts):
        problems.append("the batch script did not ask for --signal=B:USR2@90")
    caught = [p.name for p in sorted(logs.glob("*_log.*")) if "SIGUSR2" in p.read_text()]
    if caught:
        problems.append("SIGUSR2 in " + ", ".join(caught))

    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        # JobID|State|ExitCode|DerivedExitCode|Elapsed, as in the PR's command.
        # The task's job only: the file also holds the end-of-campaign hook's.
        job = str(task["slurm_job_id"]).split("_")[0]
        rows = [r for r in rows if len(r) > 4 and r[0].split("_")[0] == job]
        found.append("sacct " + ", ".join(f"{r[1]} after {r[4]}" for r in rows))
        if [r[1] for r in rows] != ["TIMEOUT"]:
            problems.append("sacct does not say TIMEOUT")
        elif seconds(rows[0][4]) < limit_s:
            problems.append(f"the job ran {rows[0][4]}, less than its {limit_s} s limit")

    verdict = "PASS" if not problems else "FAIL (" + "; ".join(problems) + ")"
    print(verdict + ": " + "; ".join(found))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
