"""Did the hook wait for the tasks, and was a hook that had not ended replaced?

Run as ``python3 check.py <campaign dir> [<sacct file>]`` once both hooks have left
the queue, after ``scut submit`` and, at once, ``scut submit --postprocess``.  The
sacct file, when given, holds the output of
``sacct -X -P -j <hook job 1>,<hook job 2> -o JobID,State,ExitCode,Elapsed``.  It
passes when:

- ``tasks.json`` records two generations of the hook, the first ``cancelled``;
- generation 1 never ran: it has no ``outcome.json`` (it was still queued behind the
  tasks when ``scancel`` took it), and with a sacct file its job is ``CANCELLED``;
- generation 2 succeeded: ``outcome.json`` has exit code 0, ``postprocess/latest``
  points at it, and its ``seen.txt`` says ``2 2``, i.e. both tasks had an
  ``outcome.json`` when it began;
- it began after the last task ended (``started_at_us`` against ``finished_at_us``);
- its ``summary.json`` has both tasks, each with the ``outcome.json`` of its run dir;
- with a sacct file, its job is ``COMPLETED``.

``python3 check.py --summary-only <campaign dir>`` checks the campaign of
``summary-only.toml`` instead: one generation, not cancelled, whose ``outcome.json``
says ``summary_only``, whose ``summary.json`` has both tasks' outcomes, and which
``postprocess/latest`` points at.

On master there is no hook: ``[postprocess]`` is ignored, and ``tasks.json`` records no
generation, so the first check fails.

It works on a copy of the campaign at another path (the run dirs are found under the
campaign directory given), so it can check a hook that was finished locally.

Stdlib-only and Python 3.9, like the wrapper.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def read_tasks(campaign: Path) -> dict:
    """``tasks.json``, with the run dirs found under ``campaign`` as it lies now.

    The campaign may have been copied from the cluster, where ``run_dir`` was
    recorded; a check that opened those paths would find no outcome and blame the hook.
    """
    data = json.loads((campaign / "tasks.json").read_text())
    built_in = data.get("campaign_dir")
    for t in data["tasks"]:
        if built_in and t["run_dir"].startswith(built_in.rstrip("/") + "/"):
            t["run_dir"] = str(campaign / t["run_dir"][len(built_in.rstrip("/")) + 1 :])
    return data


def states(sacct: Path) -> dict[str, str]:
    """sacct's ``-P`` output: job id -> state, from the header's columns."""
    lines = sacct.read_text().splitlines()
    columns = {name: i for i, name in enumerate(lines[0].split("|"))}
    rows = [line.split("|") for line in lines[1:] if line]
    return {row[columns["JobID"]]: row[columns["State"]] for row in rows}


def first_generation(campaign: Path, run: dict) -> tuple[str, list[str]]:
    """Generation 1: cancelled while queued, so it never ran."""
    problems = []
    if not run.get("cancelled"):
        problems.append("generation 1 is not marked cancelled")
    if (campaign / "postprocess" / "1" / "outcome.json").exists():
        problems.append("generation 1 ran, although it was replaced while queued")
        return "generation 1 ran", problems
    return "generation 1 cancelled before it ran", problems


def second_generation(campaign: Path, data: dict) -> tuple[str, list[str]]:
    """Generation 2: it succeeded, after every task, and ``latest`` is it."""
    problems = []
    path = campaign / "postprocess" / "2"
    outcome = (
        json.loads((path / "outcome.json").read_text()) if (path / "outcome.json").is_file() else {}
    )
    if outcome.get("exit_code") != 0:
        problems.append(f"generation 2 did not succeed (outcome: {outcome or 'none'})")
    seen = (path / "seen.txt").read_text().strip() if (path / "seen.txt").is_file() else "nothing"
    if seen != "2 2":
        problems.append(f"the hook began before the tasks had ended (seen: {seen})")
    latest = campaign / "postprocess" / "latest"
    if not latest.is_symlink() or latest.readlink().name != "2":
        problems.append("postprocess/latest does not point at generation 2")
    ended = [
        json.loads((Path(t["run_dir"]) / "outcome.json").read_text())["finished_at_us"]
        for t in data["tasks"]
        if (Path(t["run_dir"]) / "outcome.json").is_file()
    ]
    problems += summary_problems(path, data)
    started = outcome.get("started_at_us")
    if started is None or not ended or started < max(ended):
        problems.append("the hook did not begin after the last task ended")
    return f"generation 2 saw {seen} tasks with an outcome", problems


def summary_problems(path: Path, data: dict) -> list[str]:
    """The generation's ``summary.json`` holds every task's ``outcome.json``, verbatim."""
    if not (path / "summary.json").is_file():
        return [f"{path.name}: no summary.json"]
    entries = json.loads((path / "summary.json").read_text())["tasks"]
    problems = []
    for t in data["tasks"]:
        own = Path(t["run_dir"]) / "outcome.json"
        want = json.loads(own.read_text()) if own.is_file() else None
        got = entries.get(t["id"], {}).get("outcome")
        if want is None or got != want:
            problems.append(f"{path.name}: summary.json has not {t['id']}'s outcome")
    return problems


def summary_only(campaign: Path) -> int:
    """The campaign of summary-only.toml: one generation, the summary and no command."""
    data = read_tasks(campaign)
    runs = data.get("postprocess_runs", [])
    path = campaign / "postprocess" / "1"
    problems = [] if len(runs) == 1 else [f"found {len(runs)} generation(s), wanted 1"]
    outcome = (
        json.loads((path / "outcome.json").read_text()) if (path / "outcome.json").is_file() else {}
    )
    if not outcome.get("summary_only") or outcome.get("exit_code") != 0:
        problems.append(
            f"generation 1 did not end as a summary alone (outcome: {outcome or 'none'})"
        )
    problems += summary_problems(path, data)
    latest = campaign / "postprocess" / "latest"
    if not latest.is_symlink() or latest.readlink().name != "1":
        problems.append("postprocess/latest does not point at generation 1")
    print(f"summary only: {len(runs)} generation(s)")
    for problem in problems:
        print(f"PROBLEM: {problem}")
    return 1 if problems else 0


def main(argv: list[str]) -> int:
    if argv[1] == "--summary-only":
        return summary_only(Path(argv[2]))
    campaign = Path(argv[1])
    data = read_tasks(campaign)
    runs = data.get("postprocess_runs", [])
    if len(runs) != 2:
        print(f"found {len(runs)} generation(s) of the hook, wanted 2")
        return 1
    found, problems = [], []
    for line, more in (first_generation(campaign, runs[0]), second_generation(campaign, data)):
        found.append(line)
        problems += more
    if len(argv) > 2:
        by_job = states(Path(argv[2]))
        for run, want in ((runs[0], "CANCELLED"), (runs[1], "COMPLETED")):
            state = by_job.get(str(run["job_id"]), "missing")
            found.append(f"job {run['job_id']}: {state}")
            if not state.startswith(want):
                problems.append(f"job {run['job_id']} is {state}, wanted {want}")
    print("; ".join(found))
    for problem in problems:
        print(f"PROBLEM: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
