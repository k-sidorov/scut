"""Does a campaign with no ``[postprocess]`` still end with a summary, and nothing else?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has left
the queue.  The campaign is sweep.toml's: two tasks and no hook command.  It
passes when ``tasks.json`` records one generation of the end-of-campaign job,
not cancelled, and:

- its ``outcome.json`` says ``summary_only`` and exit code 0;
- its ``summary.json`` has both tasks, each with the ``outcome.json`` of its run dir;
- ``postprocess/latest`` points at generation 1;
- with a sacct file, its job is ``COMPLETED``.

The same campaign with a hook command is the rehearsal ``postprocess``.  On
master there is no summary job without a hook, so ``tasks.json`` records no
generation and the check fails.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    data = json.loads((campaign / "tasks.json").read_text())
    runs = data.get("postprocess_runs", [])
    path = campaign / "postprocess" / "1"
    problems = [] if len(runs) == 1 else [f"found {len(runs)} generation(s), wanted 1"]
    if runs and runs[0].get("cancelled"):
        problems.append("generation 1 is marked cancelled")

    outcome_file = path / "outcome.json"
    outcome = json.loads(outcome_file.read_text()) if outcome_file.is_file() else {}
    if not outcome.get("summary_only") or outcome.get("exit_code") != 0:
        problems.append(
            f"generation 1 did not end as a summary alone (outcome: {outcome or 'none'})"
        )

    summary_file = path / "summary.json"
    entries = json.loads(summary_file.read_text())["tasks"] if summary_file.is_file() else {}
    for t in data["tasks"]:
        own = Path(t["run_dir"]) / "outcome.json"
        want = json.loads(own.read_text()) if own.is_file() else None
        if want is None or entries.get(t["id"], {}).get("outcome") != want:
            problems.append(f"summary.json has not {t['id']}'s outcome")

    latest = campaign / "postprocess" / "latest"
    if not latest.is_symlink() or latest.readlink().name != "1":
        problems.append("postprocess/latest does not point at generation 1")

    found = f"{len(runs)} generation(s), summary of {len(entries)} task(s)"
    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        states = [r[1] for r in rows if len(r) > 1]
        found += ", sacct " + ", ".join(states)
        if not states or any(s != "COMPLETED" for s in states):
            problems.append("sacct does not say COMPLETED")
    print(("PASS" if not problems else "FAIL (" + "; ".join(problems) + ")") + ": " + found)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
