"""Did a SIGKILLed wrapper leave everything its program printed in the run dir?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has
left the queue.  The program prints 20 lines to stdout and 20 to stderr, then
kills its own wrapper (see sweep.toml).  It passes when:

- the run dir's ``stdout`` and ``stderr`` have all 20 lines each (#57: they
  are written per line, so a kill loses none);
- there is no ``outcome.json``: nothing was left to write it, as for any
  SIGKILLed wrapper (the task stays ``submitted`` in ``scut status``);
- with a sacct file, the job is not ``COMPLETED``.

On master the two files are empty: they were block-buffered and written on
close, which a SIGKILL never reaches (#57).

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

LINES = 20


def count(path: Path) -> int:
    return len(path.read_text().splitlines()) if path.is_file() else 0


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    [task] = json.loads((campaign / "tasks.json").read_text())["tasks"]
    run_dir = Path(task["run_dir"])
    out, err = count(run_dir / "stdout"), count(run_dir / "stderr")
    problems = []
    if (out, err) != (LINES, LINES):
        problems.append(f"stdout has {out} lines and stderr {err}, not {LINES} each")
    if (run_dir / "outcome.json").exists():
        problems.append("outcome.json exists: the wrapper was not killed")
    found = f"stdout {out} lines, stderr {err} lines"
    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        # The task's job only: the file also holds the end-of-campaign hook's.
        job = str(task["slurm_job_id"]).split("_")[0]
        states = [r[1] for r in rows if len(r) > 1 and r[0].split("_")[0] == job]
        found += ", sacct " + ", ".join(states)
        if states == ["COMPLETED"]:
            problems.append("sacct says COMPLETED: nothing was killed")
    print(("PASS" if not problems else "FAIL (" + "; ".join(problems) + ")") + ": " + found)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
