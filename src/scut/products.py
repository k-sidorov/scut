"""Declared products: whether a task made its files, and getting them out.

``done`` means exit 0.  A program that treats a timeout or a rejection as data
exits 0 without its output, so "made the thing" is a separate fact, recorded
next to ``status`` as ``produced``:

    produced = exit 0, no forwarded signal, every declared product non-empty

The wrapper decides it after the run has exited and writes it to the run's
``outcome.json`` (see ``wrap.py``).  It is never decided from what happens to
be lying in a run dir, so a killed task is never ``produced``.

``scut collect`` places each produced task's product at
``DIR/<run name><suffix>``.  The run name is the task id minus the program and
the variant when the campaign has only one of each, so it keeps the run dirs'
no-collision guarantee (invariant 2) instead of re-deriving names by stem.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .config import Refusal
from .halt import halted_outcome, put_back
from .model import Task, TasksFile
from .tasks import variant_slug
from .wrap import OUTCOME_FILE

LINK_MODES = ("hard", "sym", "copy")


def read_outcome(run_dir: str | Path) -> dict[str, Any] | None:
    try:
        out: dict[str, Any] = json.loads((Path(run_dir) / OUTCOME_FILE).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return out


def is_produced(task: Task) -> bool:
    return task.get("produced") is True


def produced_from(code: int | None, outcome: dict[str, Any] | None) -> bool:
    """A runner's verdict: the wrapper's, but only for the exit it just saw."""
    return bool(code == 0 and outcome and outcome.get("produced") and outcome.get("exit_code") == 0)


def reconcile(data: TasksFile) -> bool:
    """Settle ``submitted`` tasks whose wrapper has written its outcome.

    Slurm runs never report back into ``tasks.json``; their ``outcome.json``
    does.  A halted run goes back to ``pending`` (`scut.halt`).  Changes `data`
    in place; the caller decides whether to persist (only ``submit``, which
    holds the lock, does).  -> whether anything changed.
    """
    changed = False
    for t in data["tasks"]:
        if t["status"] != "submitted":
            continue
        out = read_outcome(t["run_dir"])
        if out is None:
            continue
        if halted_outcome(out):
            put_back(t, out)
            changed = True
            continue
        code = out.get("exit_code")
        t["status"] = "done" if code == 0 and out.get("signal") is None else "failed"
        t["exit_code"] = code
        if out.get("signal") is not None:
            t["killed_by"] = out["signal"]
        if t.get("products"):
            t["produced"] = produced_from(code, out)
        changed = True
    return changed


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def run_names(tasks: list[Task]) -> dict[str, str]:
    """Task id -> collected name: the id minus a prefix that every task shares."""
    single_program = len({t["program"] for t in tasks}) == 1
    single_variant = len({variant_slug(t.get("factors") or {}) for t in tasks}) == 1
    names = {}
    for t in tasks:
        parts = t["id"].split("/")
        if single_program:
            parts = parts[1:]
        slug = variant_slug(t.get("factors") or {})
        if single_variant and slug and parts and parts[0] == slug:
            parts = parts[1:]
        names[t["id"]] = "/".join(parts)
    return names


class CollectRefused(Refusal):
    """Collecting would lose or overwrite something.  One type for every reason,
    as with `extend.ExtendRefused`; the message says which."""


def _place(src: Path, target: Path, link: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.scut-tmp")
    tmp.unlink(missing_ok=True)
    try:
        if link == "hard":
            os.link(src, tmp)
        elif link == "sym":
            tmp.symlink_to(src.resolve())
        else:
            shutil.copy2(src, tmp)
    except OSError as e:
        if link == "hard" and e.errno == errno.EXDEV:  # across file systems
            raise CollectRefused(
                f"cannot hard-link {src} into {target.parent}: different file systems",
                "pass --link copy (or --link sym)",
            ) from e
        raise
    tmp.replace(target)


@dataclass(frozen=True)
class Collection:
    """A campaign, read for collecting one product."""

    tasks: list[Task]  # those declaring `product`, reconciled in memory
    product: str
    names: dict[str, str]  # task id -> collected name, see `run_names`


def read_campaign(tasks_path: Path) -> TasksFile:
    """``tasks.json`` for reading, with run dirs under wherever it is now.

    A campaign run at one site is often analysed at another: the numbered dir
    is copied over, and the paths it recorded (``run_dir``) point into a
    machine that is not this one.  Every run dir lies under the numbered dir
    it was built in (``campaign_dir``), so it is found again relative to
    `tasks_path`.  In memory only: for readers (``status``, ``collect``),
    never for a writer, which must keep the paths its runs write to.
    """
    data: TasksFile = json.loads(tasks_path.read_text())
    built_in = data.get("campaign_dir")
    here = tasks_path.parent
    if built_in is None or (Path(built_in).is_dir() and Path(built_in).samefile(here)):
        return data
    for t in data["tasks"]:
        try:
            rel = Path(t["run_dir"]).relative_to(built_in)
        except ValueError:  # not under it: leave it as recorded
            continue
        t["run_dir"] = str(here / rel)
    return data


def prepare_collection(tasks_path: Path, product: str | None = None) -> Collection:
    """Read the campaign and settle which product to collect.  Read-only: the
    reconciliation stays in memory.  Raises `CollectRefused`."""
    data = read_campaign(tasks_path)
    reconcile(data)
    tasks = data["tasks"]
    declared = sorted({p for t in tasks for p in t.get("products", [])})
    if product is None:
        if len(declared) != 1:
            raise CollectRefused(
                f"{tasks_path} declares {len(declared)} products {declared}; say which one",
                "pass --product NAME",
            )
        product = declared[0]
    if product not in declared:
        raise CollectRefused(
            f"no task in {tasks_path} declares product {product!r}",
            f"declared products: {declared}"
            if declared
            else "add `products = [...]` to the [program] block and rebuild",
        )
    # Names over the whole campaign: whether the program or the variant can be
    # dropped depends on every task, not just those declaring this product.
    return Collection(
        tasks=[t for t in tasks if product in t.get("products", [])],
        product=product,
        names=run_names(tasks),
    )


@dataclass(frozen=True)
class Step:
    """What collecting one task comes to.

    ``not_produced``: no product to collect (``target`` is ``None``).
    ``changed``: its file no longer matches its outcome; left alone.
    ``skip``: ``target`` already holds it.  ``place``: put it at ``target``.
    """

    task: Task
    action: Literal["not_produced", "changed", "skip", "place"]
    src: Path | None = None
    target: Path | None = None


def plan_task(t: Task, product: str, target: Path, *, replace: bool = False) -> Step:
    """Decide what collecting `product` of task `t` to `target` would do.
    Touches nothing.  Raises `CollectRefused` on a conflicting target."""
    out = read_outcome(t["run_dir"]) if is_produced(t) else None
    rec = (out or {}).get("products", {}).get(product)
    if not (out and out.get("produced") and rec):
        # Includes a forced rerun in flight: its outcome is gone already.
        return Step(t, "not_produced")
    src = Path(t["run_dir"]) / product
    if not src.is_file() or _sha256(src) != rec["sha256"]:
        return Step(t, "changed", src, target)
    if target.exists() and (target.samefile(src) or _sha256(target) == rec["sha256"]):
        return Step(t, "skip", src, target)
    if (target.exists() or target.is_symlink()) and not replace:
        raise CollectRefused(
            f"{target} already holds a different {product} than "
            f"{t['id']} produced; a rerun changed a product that "
            f"may already have been consumed",
            "pass --replace if that is intended",
        )
    return Step(t, "place", src, target)


def collect(
    tasks_path: Path,
    *,
    into: Path,
    product: str | None = None,
    suffix: str = "",
    link: str = "hard",
    replace: bool = False,
) -> dict[str, Any]:
    """Place every produced task's `product` under `into`.  Read-only on the
    campaign, so it is safe while the campaign runs."""
    c = prepare_collection(tasks_path, product)
    steps: list[Step] = []
    claimed: dict[Path, str] = {}
    for t in c.tasks:
        step = plan_task(t, c.product, into / (c.names[t["id"]] + suffix), replace=replace)
        if step.target is not None:
            if step.target in claimed:
                raise CollectRefused(
                    f"{claimed[step.target]} and {t['id']} would both "
                    f"be collected to {step.target}",
                    "use distinct inputs or a different --suffix",
                )
            claimed[step.target] = t["id"]
        steps.append(step)

    # Every refusal has happened above, before anything was touched.
    for step in steps:
        if step.action == "place":
            assert step.src is not None  # noqa: S101 -- narrowing
            assert step.target is not None  # noqa: S101 -- narrowing
            _place(step.src, step.target, link)

    def having(action: str) -> list[Task]:
        return [s.task for s in steps if s.action == action]

    return {
        "tasks_path": str(tasks_path),
        "into": str(into),
        "product": c.product,
        "collected": len(having("place")),
        "skipped": len(having("skip")),
        "changed_since_outcome": [t["id"] for t in having("changed")],
        "not_produced": [
            {
                "id": t["id"],
                "file": t["file"],
                "status": t["status"],
                "exit_code": t.get("exit_code", t.get("last_exit_code")),
            }
            for t in having("not_produced")
        ],
    }
