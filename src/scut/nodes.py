"""Recovering which node each task actually ran on, from Slurm accounting.

Why this exists: task ordering can only **bias** placement, never fix it.
``tasks.py`` emits an input's variants adjacently so Slurm tends to pack them
onto one node, but it fills a node and moves on, so pairs straddling a fill
boundary split (measured: ~81% co-located, every split at a boundary).  Rather
than fight the scheduler, record the node and let the analysis condition on it
-- **a split pair is only a problem if you cannot see that it split.**

Nothing here needs to run before the experiment: ``sacct`` retains this after
the fact, so it works on campaigns already in flight or long finished.

Each node's **features** (``sinfo``'s ``%f``: CPU vendor and model, on sites
that label them) come from one ``sinfo`` call at report time, not from a
per-task record: a partition that mixes CPU types (Monash M3 has both Intel
and AMD nodes) can put two inputs on different hardware even when each
input's arms share a node, and the analysis has to be able to see that.  They
are the node's features *now*, which is right unless a node was relabelled
since the run.  A saved sacct may come from another cluster, so with
``--sacct-file`` this machine's sinfo is never asked; ``--sinfo-file`` gives
the features instead.  The ``sinfo`` listing is the one ``scut doctor`` reads
(`scut.doctor.queries.SINFO_QUERY`), run and parsed the same way, so a
failure or a mix of node kinds shows in the doctor's report too.
"""

from __future__ import annotations

import csv
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from .config import ScutError
from .doctor import machine
from .doctor.queries import SINFO_QUERY, parse_nodes
from .model import Task, TasksFile
from .products import read_outcomes, rebase_run_dirs
from .tasks import variant_slug

FIELDS = ["JobID", "NodeList", "State", "Elapsed"]

#: The columns of ``nodes.tsv``.  ``features`` is last: added later, so
#: scripts that read by position still work.
HEADER = [
    "task_id",
    "program",
    "variant",
    "instance",
    "slurm_job_id",
    "node",
    "state",
    "elapsed",
    "features",
]
#: Added for a GPU campaign only, so that other reports keep their columns.
GPU_HEADER = ["gpu", "gpu_uuid"]


@dataclass(frozen=True, slots=True)
class SacctRow:
    """What sacct says about one array task."""

    #: The node it ran on; empty if it has not started.
    node: str
    #: Slurm's job state: ``COMPLETED``, ``TIMEOUT``, ...
    state: str
    #: Wall time, as sacct prints it (``[D-]HH:MM:SS``).
    elapsed: str


#: For a task sacct has no row for: still pending, or purged from accounting.
NO_ROW = SacctRow(node="", state="", elapsed="")


def base_job_ids(tasks: list[Task]) -> list[str]:
    """The array job ids to query, i.e. everything before the ``_<index>`` suffix."""
    ids = set()
    for t in tasks:
        jid = t.get("slurm_job_id")
        if jid:
            ids.add(str(jid).split("_")[0])
    return sorted(ids)


def query_sacct(job_ids: list[str]) -> str:
    cmd = [
        "sacct",
        "-j",
        ",".join(job_ids),
        f"--format={','.join(FIELDS)}",
        "--parsable2",
        "--noheader",
    ]
    logger.debug(f"running: {' '.join(cmd)}")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise ScutError(
            "sacct not found — run this on a login node, or pass --sacct-file"
        ) from None
    if r.returncode != 0:
        raise ScutError(f"sacct failed ({r.returncode}): {r.stderr.strip()}")
    return r.stdout


def query_sinfo() -> str:
    """`SINFO_QUERY`'s output, or ``""`` if it did not answer: the features are
    an addition to the report, never a reason not to write it."""
    match machine.run(SINFO_QUERY):
        case machine.Answer(stdout):
            return stdout
        case machine.Failure() | machine.Timeout() as failed:
            logger.warning(f"{failed.why()}; node features left empty")
            return ""


def node_features(text: str) -> dict[str, str]:
    """Node -> its features, comma-separated as ``sinfo`` prints them; a node
    is listed once per partition, with the same features each time."""
    return {n.name: ",".join(n.features) for n in parse_nodes(text)}


def parse_sacct(text: str) -> dict[str, SacctRow]:
    """JobID -> its row, whole array tasks only.

    ``sacct`` emits a row per job *step* as well (``<id>.batch``,
    ``<id>.extern``); those repeat the node and would overwrite the parent row
    with a step's State, so anything with a dot in its JobID is dropped.
    """
    out = {}
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) < len(FIELDS):
            continue
        job_id = parts[0]
        if "." in job_id:
            continue
        out[job_id] = SacctRow(node=parts[1], state=parts[2], elapsed=parts[3])
    return out


def _add_gpus(rows: list[dict[str, str]], data: TasksFile, tasks_path: Path) -> list[str]:
    """Each row's GPU, from its task's ``outcome.json`` (Slurm's device index
    does not say which card).  -> the columns added: none for a campaign that
    asks for no GPU, whose outcomes are then not read."""
    if not data.get("resource_limits", {}).get("gpus"):
        return []
    rebase_run_dirs(data, tasks_path)  # a copied campaign's runs are beside it
    submitted = [t for t in data["tasks"] if t.get("slurm_job_id")]
    outcomes = read_outcomes(submitted)
    for row, task in zip(rows, submitted, strict=True):
        gpus = (outcomes.get(task["id"]) or {}).get("gpus") or []
        row["gpu"] = ",".join(g.get("name", "") for g in gpus)
        row["gpu_uuid"] = ",".join(g.get("uuid", "") for g in gpus)
    models = sorted({r["gpu"] for r in rows if r["gpu"]})
    if len(models) > 1:
        logger.warning(
            f"tasks ran on different GPU models ({'; '.join(models)}): if timings are "
            f"compared, condition on `gpu`, or keep a campaign to one partition"
        )
    return GPU_HEADER


def collect(
    tasks_path: Path,
    output: Path | None = None,
    sacct_file: Path | None = None,
    sinfo_file: Path | None = None,
) -> int:
    data: TasksFile = json.loads(tasks_path.read_text())
    tasks = data["tasks"]
    submitted = [t for t in tasks if t.get("slurm_job_id")]
    if not submitted:
        raise ScutError("no task in this tasks.json has a slurm_job_id — nothing was submitted yet")

    text = sacct_file.read_text() if sacct_file else query_sacct(base_job_ids(submitted))
    acct = parse_sacct(text)
    logger.debug(f"sacct returned {len(acct)} array-task rows")
    if sinfo_file:
        features = node_features(sinfo_file.read_text())
    elif sacct_file:  # perhaps another cluster's: this one's nodes would be wrong
        features = {}
    else:
        features = node_features(query_sinfo())

    out_path = output or tasks_path.parent / "nodes.tsv"
    rows: list[dict[str, str]] = []
    missing = 0
    for t in submitted:
        jid = str(t["slurm_job_id"])
        row = acct.get(jid, NO_ROW)
        missing += not row.node
        # id is "<program>/<variant>/<input>/<name>" (tasks.build_tasks), with
        # the variant left out when there are no factors; what the arms share is
        # everything after them.  Not the last segment: a name is a glob-relative
        # path, so many inputs end in the same file name.
        program = t.get("program") or t["id"].partition("/")[0]
        variant = variant_slug(t.get("factors") or {})
        instance = t["id"].removeprefix("/".join(x for x in (program, variant) if x) + "/")
        rows.append(
            {
                "task_id": t["id"],
                "program": program,
                "variant": variant,
                "instance": instance,
                "slurm_job_id": jid,
                "node": row.node,
                "state": row.state,
                "elapsed": row.elapsed,
                "features": features.get(row.node, ""),
            }
        )

    with out_path.open("w", newline="") as f:
        header = [*HEADER, *_add_gpus(rows, data, tasks_path)]
        out = csv.DictWriter(f, fieldnames=header, delimiter="\t", lineterminator="\n")
        out.writeheader()
        out.writerows(rows)

    # The headline number: of inputs whose arms all have a node, how many shared one.
    from .snapshot.model import (
        Colocation,
        Placement,
    )  # lazily: `cli` imports this for every command

    co = Colocation.of(
        Placement(r["instance"], f"{r['program']}/{r['variant']}", r["node"]) for r in rows
    )
    hardware: dict[str, set[str]] = {}  # input -> the feature sets its arms ran on
    for r in rows:
        if r["features"]:
            hardware.setdefault(r["instance"], set()).add(r["features"])
    if co.complete:
        logger.info(
            f"co-located: {co.same}/{co.complete} "
            f"({100 * co.same / co.complete:.0f}%) of inputs ran every arm on one node"
        )
    kinds = set().union(*hardware.values()) if hardware else set()
    if len(kinds) > 1:
        mixed = sum(1 for v in hardware.values() if len(v) > 1)
        logger.warning(
            f"tasks ran on {len(kinds)} different node feature sets "
            f"({'; '.join(sorted(kinds))}); {mixed} input(s) ran arms on different ones. "
            f"If timings are compared, condition on `features`, or pin one with "
            f"[slurm] constraint"
        )
    if missing:
        logger.warning(
            f"{missing} task(s) had no sacct row — still pending, or purged "
            f"past the accounting retention window"
        )
    logger.success(f"wrote {len(rows)} rows to {out_path}")
    return 0
