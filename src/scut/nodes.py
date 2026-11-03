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
per-task record: a partition that mixes CPU types (Monash M3's ``comp`` mixes
Intel and AMD) can put two inputs on different hardware even when each
input's arms share a node, and the analysis has to be able to see that.  They
are the node's features *now*, which is right unless a node was relabelled
since the run.  A saved sacct may come from another cluster, so with
``--sacct-file`` this machine's sinfo is never asked; ``--sinfo-file`` gives
the features instead.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from .config import ScutError
from .model import Task

FIELDS = ["JobID", "NodeList", "State", "Elapsed"]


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


@dataclass(frozen=True, slots=True)
class Arm:
    """One arm of a comparison: what the tasks of one input differ in."""

    program: str
    #: The variant slug, ``""`` without factors.
    variant: str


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


#: ``sinfo``'s query for each node's features, ``node|feature,feature``.
SINFO_QUERY = ["sinfo", "-N", "-h", "-o", "%N|%f"]


def query_sinfo() -> str:
    """`SINFO_QUERY`'s output, or ``""`` if it fails: the features are an
    addition to the report, never a reason not to write it."""
    try:
        r = subprocess.run(SINFO_QUERY, capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning(f"sinfo could not be run ({e}); node features left empty")
        return ""
    if r.returncode != 0:
        logger.warning(f"sinfo failed ({r.returncode}): {r.stderr.strip()}; features left empty")
        return ""
    return r.stdout


def parse_sinfo(text: str) -> dict[str, str]:
    """Node -> its features; ``sinfo -N`` repeats a node per partition."""
    out = {}
    for line in text.splitlines():
        node, sep, features = line.strip().partition("|")
        if sep and node:
            out[node] = features.strip()
    return out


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


def collect(
    tasks_path: Path,
    output: Path | None = None,
    sacct_file: Path | None = None,
    sinfo_file: Path | None = None,
) -> int:
    tasks: list[Task] = json.loads(tasks_path.read_text())["tasks"]
    submitted = [t for t in tasks if t.get("slurm_job_id")]
    if not submitted:
        raise ScutError("no task in this tasks.json has a slurm_job_id — nothing was submitted yet")

    text = sacct_file.read_text() if sacct_file else query_sacct(base_job_ids(submitted))
    acct = parse_sacct(text)
    logger.debug(f"sacct returned {len(acct)} array-task rows")
    if sinfo_file:
        features = parse_sinfo(sinfo_file.read_text())
    elif sacct_file:  # perhaps another cluster's: this one's nodes would be wrong
        features = {}
    else:
        features = parse_sinfo(query_sinfo())

    out_path = output or tasks_path.parent / "nodes.tsv"
    rows, missing = [], 0
    for t in submitted:
        jid = str(t["slurm_job_id"])
        row = acct.get(jid, NO_ROW)
        missing += not row.node
        # id is "<program>/<variant>/<input>/<name>"; what the arms share is
        # everything after the variant.
        program = t.get("program") or t["id"].partition("/")[0]
        variant = "+".join(f"{k}={v}" for k, v in (t.get("factors") or {}).items())
        instance = t["id"].split("/")[-1]
        rows.append(
            (
                t["id"],
                program,
                variant,
                instance,
                jid,
                row.node,
                row.state,
                row.elapsed,
                features.get(row.node, ""),
            )
        )

    with out_path.open("w") as f:
        # features is last: added later, so scripts that read by position still work.
        f.write(
            "task_id\tprogram\tvariant\tinstance\tslurm_job_id\tnode\tstate\telapsed\tfeatures\n"
        )
        for r in rows:
            f.write("\t".join(r) + "\n")

    # The headline number: of inputs whose arms all have a node, how many shared one.
    by_instance: dict[str, dict[Arm, str]] = {}
    hardware: dict[str, set[str]] = {}  # input -> the feature sets its arms ran on
    for _, program, variant, instance, _, node, _, _, feats in rows:
        if node:
            by_instance.setdefault(instance, {})[Arm(program, variant)] = node
        if feats:
            hardware.setdefault(instance, set()).add(feats)
    complete = {i: v for i, v in by_instance.items() if len(v) > 1}
    same = sum(1 for v in complete.values() if len(set(v.values())) == 1)
    if complete:
        logger.info(
            f"co-located: {same}/{len(complete)} "
            f"({100 * same / len(complete):.0f}%) of inputs ran every arm on one node"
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
