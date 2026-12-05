"""``scut build --extend``: more inputs for an existing campaign.

The config is expanded again and only the tasks whose identity (program,
factor values, input file) is new are appended, as ``pending``.  Existing
tasks keep their id, status, run dir and history, so the next ``submit`` runs
exactly the new ones and the corpus stays one campaign rather than N batches.

Extending is for "more inputs", not for "a different experiment", so it
refuses when anything that defines an existing task has changed.  A changed
``-D`` therefore passes exactly when it changes no existing task -- one that
only widens a glob does not.  The same goes for declared dependencies: the
declarations must match the campaign's, and so must their fingerprints now
(see `scut.dependencies`).  A different experiment is a new ``build``, and
invariant 3 is untouched.

New *arms* of an old input are refused unless asked for: they would run at
another time, in another submission, maybe on other nodes than the old arms,
which is the confound invariant 1 exists to prevent.  New inputs carry no such
risk; all of their arms are new together.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import abort, clock, dependencies
from .config import Refusal
from .model import Config, ExtensionRecord, FactorValue, Task, TasksFile, Tokens
from .submit.common import persist, task_lock
from .tasks import build_tasks

#: What defines a task.  Status, timestamps and job ids are its history.
DEFINING = (
    "program",
    "factors",
    "file",
    "kind",
    "command",
    "parser",
    "redirect",
    "output_envs",
    "products",
)


def _definition(t: Task) -> dict[str, Any]:
    d = {k: t.get(k) for k in DEFINING}
    d["products"] = t.get("products", [])
    d["run_dir"] = str(Path(t["run_dir"]).resolve())
    return d


class ExtendRefused(Refusal):
    """This config cannot extend this campaign.  One type for every reason: the
    message says which, and callers only ever need to tell it from other
    refusals, not the reasons from each other."""


@dataclass(frozen=True)
class Extension:
    """What `plan_extension` found the rebuild adds to a campaign."""

    added: list[Task]  # in rebuild order, so still instance-major
    new_arms: int  # how many of `added` are arms of old inputs
    factors: dict[str, list[FactorValue]]
    level_tokens: dict[str, dict[str, Tokens]]
    variants_per_instance: int


def plan_extension(
    data: TasksFile, cfg: Config, version_dir: Path, *, allow_new_arms: bool = False
) -> Extension:
    """Rebuild `cfg` against the campaign in `data`, and check that the result
    only *adds* to it.  Pure: no lock, no write.  Raises `ExtendRefused`."""
    root = Path(cfg.experiment_root)
    if root.resolve() != version_dir.parent:
        raise ExtendRefused(
            f"this config's experiment_root is {root}, but the "
            f"campaign lives under {version_dir.parent}",
            "pass the -D values the campaign was built with",
        )
    for key, ours in (("slurm", cfg.slurm), ("resource_limits", cfg.resource_limits)):
        theirs = data.get(key)
        if ours != theirs:
            raise ExtendRefused(
                f"[{key}] differs from the campaign's: {ours} vs {theirs}",
                "extending is for more inputs; a different experiment "
                "is a new `scut build` without --extend",
            )

    _check_dependencies(data, cfg)

    rebuilt, per_instance = build_tasks(cfg, root / version_dir.name / "experiments")
    by_id = {t["id"]: t for t in rebuilt}
    for old in data["tasks"]:
        new = by_id.get(old["id"])
        if new is None:
            raise ExtendRefused(
                f"task {old['id']} ({old['file']}) is not in the "
                f"rebuilt task list: an input was removed or a glob "
                f"narrowed",
                "extending only adds inputs; restore the input, or make a new campaign",
            )
        a, b = _definition(old), _definition(new)
        diff = next((k for k in a if a[k] != b[k]), None)
        if diff is not None:
            raise ExtendRefused(
                f"task {old['id']} changed its {diff}: {a[diff]!r} -> {b[diff]!r}",
                "extending is for more inputs; a changed experiment "
                "is a new `scut build` without --extend",
            )

    old_ids = {t["id"] for t in data["tasks"]}
    old_files = {t["file"] for t in data["tasks"]}
    added = [t for t in rebuilt if t["id"] not in old_ids]
    new_arms = [t for t in added if t["file"] in old_files]
    if new_arms and not allow_new_arms:
        raise ExtendRefused(
            f"{len(new_arms)} new task(s) are new arms of inputs the "
            f"campaign already has, e.g. {new_arms[0]['id']}. They "
            f"would run at a different time, in a different "
            f"submission, maybe on different nodes from the old arms: "
            f"the confound instance-major ordering exists to prevent",
            "make a new campaign, or pass --allow-new-arms if a "
            "comparison across that boundary is acceptable",
        )
    return Extension(
        added=added,
        new_arms=len(new_arms),
        factors=cfg.levels(),
        level_tokens=cfg.level_tokens(),
        variants_per_instance=per_instance,
    )


def _check_dependencies(data: TasksFile, cfg: Config) -> None:
    """The new tasks must run against what the old ones ran against: the same
    declarations, and the same fingerprints now as at build.  Every difference
    is reported at once, so that one round of fixes is enough."""
    recorded = data.get("dependencies", {})
    ours = {name: dependencies.as_declared(spec) for name, spec in cfg.dependencies.items()}
    theirs = {name: dependencies.declared(rec) for name, rec in recorded.items()}
    found = [
        f"[dependency.{n}] differs from the campaign's: "
        f"{ours.get(n, 'not declared')} vs {theirs.get(n, 'not declared')}"
        for n in sorted(set(ours) | set(theirs))
        if ours.get(n) != theirs.get(n)
    ]
    # A changed declaration is reported as such; the rest are fingerprinted again.
    found += dependencies.changes({n: r for n, r in recorded.items() if ours.get(n) == theirs[n]})
    if found:
        raise ExtendRefused(
            "the new tasks would not run against what the old ones ran against:\n  "
            + "\n  ".join(found),
            "restore the recorded dependencies; a different experiment "
            "is a new `scut build` without --extend",
        )


def extend(
    tasks_path: Path,
    cfg: Config,
    variables: dict[str, str],
    config_path: Path,
    *,
    variable_sources: dict[str, str] | None = None,
    allow_new_arms: bool = False,
) -> dict[str, Any]:
    tasks_path = tasks_path.resolve()  # `latest` -> its number
    with task_lock(tasks_path) as held:
        if not held:
            raise ExtendRefused(
                f"{tasks_path} is locked by a running scut run",
                "extend it after that run finishes (scut schedule list)",
            )
        abort.check(tasks_path)
        data: TasksFile = json.loads(tasks_path.read_text())
        ext = plan_extension(data, cfg, tasks_path.parent, allow_new_arms=allow_new_arms)

        data["tasks"].extend(ext.added)
        data["factors"] = ext.factors
        # As at build: a level added with --allow-new-arms must not run while
        # the campaign has no record of what its name meant.
        if ext.level_tokens:
            data["level_tokens"] = ext.level_tokens
        data["variants_per_instance"] = ext.variants_per_instance
        # The hook is not a task, so a changed one does not change the campaign:
        # the config as it is now says what runs after the new work.
        if cfg.postprocess:
            data["postprocess"] = cfg.postprocess
        else:
            data.pop("postprocess", None)
        record: ExtensionRecord = {
            "at": clock.iso(clock.now()),
            "config": str(config_path),
            "config_sha256": hashlib.sha256(Path(config_path).read_bytes()).hexdigest(),
            "variables": variables,
            "variable_sources": variable_sources or {},
            "added": len(ext.added),
            "new_arms": ext.new_arms,
            "allow_new_arms": allow_new_arms,
        }
        data.setdefault("extensions", []).append(record)
        persist(data, tasks_path)
    return {
        "tasks_path": str(tasks_path),
        "added": len(ext.added),
        "new_arms": ext.new_arms,
        "total": len(data["tasks"]),
    }
