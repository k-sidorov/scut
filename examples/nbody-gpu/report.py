"""The n-body campaign's postprocess hook: the answer, averaged over the seeds.

    python3 report.py <summary.json> <tasks.json> <escapers.csv>

Writes one CSV row per initial virial ratio and prints the same table: the
mean fraction of stars that escaped, with its standard error over the seeds,
and the worst energy drift, which says whether to believe the row.

Which runs finished, and well, comes from summary.json; the numbers from each
of those runs' result.json.  Stdlib only, Python 3.9+, as on a compute node.
"""

import csv
import json
import math
import statistics
import sys
from pathlib import Path

COLUMNS = ["q", "runs", "escaped_percent", "std_error", "half_mass_radius", "worst_energy_drift"]


def main() -> int:
    summary_path, tasks_path, csv_path = (Path(a) for a in sys.argv[1:4])
    summary = json.loads(summary_path.read_text())["tasks"]
    by_q: dict = {}
    missing = 0
    for t in json.loads(tasks_path.read_text())["tasks"]:
        outcome = (summary.get(t["id"]) or {}).get("outcome") or {}
        if outcome.get("exit_code") != 0:
            missing += 1
            continue
        result = json.loads((Path(t["run_dir"]) / "result.json").read_text())
        by_q.setdefault(result["q"], []).append(result)

    rows = []
    for q, runs in sorted(by_q.items()):
        escaped = [100 * r["escaped_fraction"] for r in runs]
        spread = statistics.stdev(escaped) / math.sqrt(len(runs)) if len(runs) > 1 else math.nan
        rows.append(
            {
                "q": q,
                "runs": len(runs),
                "escaped_percent": round(statistics.mean(escaped), 2),
                "std_error": round(spread, 2),
                "half_mass_radius": round(statistics.mean(r["half_mass_radius"] for r in runs), 3),
                "worst_energy_drift": float(f"{max(r['energy_drift'] for r in runs):.1e}"),
            }
        )

    with csv_path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    print(("{:>18}  " * len(COLUMNS)).format(*COLUMNS))
    for row in rows:
        print(("{:>18}  " * len(COLUMNS)).format(*(row[c] for c in COLUMNS)))
    if missing:
        print(f"{missing} task(s) did not finish well and are not counted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
