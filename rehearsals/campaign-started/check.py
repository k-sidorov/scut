"""Did the first task to start say so, once, while the campaign was running?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once the job has
left the queue, in a shell with the same ``XDG_STATE_HOME`` the campaign was
submitted from (the nodes wrote their alerts into that store).  It passes when:

- the store holds exactly one ``campaign.started`` alert for this campaign,
  whose ``detail`` names the array job of the tasks (``slurm_job_id`` of the
  tasks in ``tasks.json``), a task position within the campaign, and a node;
- ``<campaign dir>/started``, the file the tasks race to create, exists;
- the alert is at least 10 s older than the campaign's ``campaign.finished``
  alert: each task sleeps 20 s, so an alert sent from the end of the first task
  (rather than from its start) would be seconds behind, not ahead;
- with a sacct file, every job of the tasks' arrays is ``COMPLETED``.

On master there is no ``campaign.started`` kind, so the store has no such alert
and the check fails.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path

MIN_LEAD_S = 10


def alerts_of(tasks_path: Path) -> list[dict]:
    """The alerts in the store that are about this campaign."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    found = []
    for path in sorted((Path(base) / "scut" / "alerts").glob("*.json")):
        record = json.loads(path.read_text())
        campaign = record.get("campaign") or {}
        if Path(campaign.get("tasks_path", "")).resolve() == tasks_path.resolve():
            found.append(record)
    return found


def main(argv: list[str]) -> int:
    campaign = Path(argv[1])
    tasks_path = campaign / "tasks.json"
    tasks_file = json.loads(tasks_path.read_text())
    tasks = tasks_file["tasks"]
    arrays = {str(t["slurm_job_id"]).split("_")[0] for t in tasks}
    problems = []
    found = []

    mine = alerts_of(tasks_path)
    started = [a for a in mine if a["kind"] == "campaign.started"]
    finished = [a for a in mine if a["kind"] == "campaign.finished"]
    found.append(f"{len(started)} campaign.started, {len(finished)} campaign.finished")
    if len(started) != 1:
        problems.append(f"{len(started)} campaign.started alerts, not 1")
    if len(finished) != 1:
        problems.append(f"{len(finished)} campaign.finished alerts, not 1")

    if started:
        detail = started[0]["detail"]
        found.append(
            f"started: task {detail.get('position')} of {detail.get('total')}, "
            f"array {detail.get('array_job_id')}, node {detail.get('host')}"
        )
        if detail.get("array_job_id") not in arrays:
            problems.append(f"array {detail.get('array_job_id')} is not one of {sorted(arrays)}")
        if detail.get("total") != len(tasks) or detail.get("position") not in range(
            1, len(tasks) + 1
        ):
            problems.append("position or total does not match tasks.json")
        if not detail.get("host"):
            problems.append("no node named")
    if not (campaign / "started").is_file():
        problems.append(f"no {campaign / 'started'}")

    if started and finished:
        lead = (
            datetime.fromisoformat(finished[0]["at"]) - datetime.fromisoformat(started[0]["at"])
        ).total_seconds()
        found.append(f"started {lead:.0f} s before the campaign finished")
        if lead < MIN_LEAD_S:
            problems.append(f"only {lead:.0f} s before the end: sent late, not at the start")

    if len(argv) > 2:
        rows = [r.split("|") for r in Path(argv[2]).read_text().splitlines()[1:] if r]
        # JobID|State|ExitCode|DerivedExitCode|Elapsed; the tasks' arrays only: the file also
        # holds the end-of-campaign hook's job.
        rows = [r for r in rows if len(r) > 4 and r[0].split("_")[0] in arrays]
        found.append("sacct " + ", ".join(r[1] for r in rows))
        if not rows or any(r[1] != "COMPLETED" for r in rows):
            problems.append("sacct does not say COMPLETED for every job")

    verdict = "PASS" if not problems else "FAIL (" + "; ".join(problems) + ")"
    print(verdict + ": " + "; ".join(found))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
