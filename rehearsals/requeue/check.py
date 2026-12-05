"""Did a requeued task keep its first attempt, and say it restarted?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has left
the queue.  The task ``requeue-once`` (see ``sweep.toml``) requeues itself on its
first attempt, so the campaign must show:

* ``attempts/0/stdout`` says "first attempt" and ``attempts/0/outcome.json``
  has ``signal`` 15: what the first attempt left was moved aside, not
  truncated or deleted by the second;
* the run dir's own ``stdout`` says "second attempt" and its ``outcome.json``
  has ``exit_code`` 0 and ``restarts`` 1.

On master the second attempt truncates ``stdout`` and removes the first
``outcome.json``, so ``attempts/`` does not exist and ``stdout`` has only the
second attempt's line.

The array tickets are printed, not judged: the first attempt reports its end
like any signalled one (scut does not tell a requeue from a time limit), so
there are three of them, not two.  When a sacct file is given its rows are
printed too: the first attempt's row (``REQUEUED``, if Slurm keeps one) is
Slurm's to show.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def read_text(path: Path) -> str:
    return path.read_text() if path.is_file() else ""


def read_json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.is_file() else {}


def check_task(task: dict) -> tuple[bool, list[str]]:
    """The checks for one requeued task.  -> whether they hold, and what was found."""
    run = Path(task["run_dir"])
    name = task["program"]
    kept = run / "attempts" / "0"
    ok = True

    first = read_json(kept / "outcome.json")
    has_first = "first attempt" in read_text(kept / "stdout")
    found = [
        f"{name}: attempts/0: stdout {'kept' if has_first else 'missing'}"
        f", outcome signal {first.get('signal')}"
    ]
    ok = ok and has_first and first.get("signal") == 15

    outcome = read_json(run / "outcome.json")
    last_ok = (
        "second attempt" in read_text(run / "stdout")
        and outcome.get("exit_code") == 0
        and outcome.get("restarts") == 1
    )
    found.append(
        f"{name}: last attempt: exit {outcome.get('exit_code')}, restarts {outcome.get('restarts')}"
        f", {read_text(run / 'stdout').strip().splitlines()[-1:] or 'no stdout'}"
    )
    return ok and last_ok, found


def main(argv: list[str]) -> int:
    campaign = Path(argv[1]).resolve()
    tasks = json.loads((campaign / "tasks.json").read_text())["tasks"]
    [task] = [t for t in tasks if t["program"] == "requeue-once"]
    ok, found = check_task(task)

    tickets = sorted(p for p in (campaign / "finished" / "arrays").glob("*/*") if p.is_file())
    found.append(f"{len(tickets)} array ticket(s) (not judged)")

    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        found.append("sacct " + ", ".join(f"{r[0]} {r[1]}" for r in rows if len(r) > 1))
    print(("PASS" if ok else "FAIL") + ": " + "; ".join(found))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
