"""Did Slurm's SIGTERM reach the run, and the run write its outcome?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the array has
left the queue.  Both arms (see ``sweep.toml``) must have an ``outcome.json``
with ``signal`` 15: the wrapper was told, forwarded the signal to its program,
and wrote its record within ``KillWait``.

On master, neither arm has an ``outcome.json``: the SIGTERM went only to
submitit's Python, whose handler logged "Bypassing signal SIGTERM" (in
``slurmlogs/``), and the wrapper and its program were killed once ``KillWait``
was up (``term-to-srun-task`` instead by the time limit, or by #59 before it).
If the ``scancel`` arm has one on master, ``scancel`` reaches the whole step,
unlike the time limit; that would be worth knowing, and the other arm still
fails there.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    tasks = json.loads((campaign / "tasks.json").read_text())["tasks"]
    found = []
    ok = True
    for task in tasks:
        outcome_path = Path(task["run_dir"]) / "outcome.json"
        if outcome_path.is_file():
            signal = json.loads(outcome_path.read_text()).get("signal")
            found.append(f"{task['program']}: outcome, signal {signal}")
            ok = ok and signal == 15
        else:
            found.append(f"{task['program']}: no outcome.json")
            ok = False
    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        found.append("sacct " + ", ".join(f"{r[0]} {r[1]}" for r in rows if len(r) > 1))
    print(("PASS" if ok else "FAIL") + ": " + "; ".join(found))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
