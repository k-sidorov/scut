"""Expanding a config into the task list: inputs x programs x factor levels.

Three properties here are load-bearing, each because getting it wrong has
already cost somebody a result.  They are enforced, not documented-and-hoped:

1. **Instance-major ordering.**  All variants of one input, then the next input.
   Program-major ordering makes every program a contiguous block, so
   ``submit`` (which slices this list in order into array chunks) puts each
   program in its own job array, submitted at its own time, landing on its own
   nodes -- confounding program with hardware exactly.  It silently destroyed
   an in-out ablation: identical iteration counts, yet j60/j90 ran 2.5-3x
   slower per iteration in the arm that happened to draw the later array.

2. **The rightmost factor varies fastest** (``itertools.product`` semantics),
   so the factor whose levels you want *adjacent in the array* goes last.
   Adjacency is what makes a paired comparison a comparison of neighbours
   rather than of two separately-scheduled populations.  A table factor
   (named levels, each a list of tokens) combines like a list factor: its
   level names are its levels, and only the command splices in their tokens.

3. **Run names are unique by construction**, derived from the input path
   relative to the fixed prefix of its glob.  Naming by stem collapsed
   ``testset_ubo500/PSP7.dzn`` and ``testset_ubo1000/PSP7.dzn`` into one
   directory and the second silently overwrote the first.  A collision is a
   hard refusal at build time.
"""

from __future__ import annotations

import glob
import itertools
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Set
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from .config import PLACEHOLDER, Refusal, ScutError
from .model import (
    Config,
    Factor,
    FactorValue,
    NodeChecks,
    TableFactor,
    Task,
    TasksFile,
    WrapperInvocation,
)

WILDCARD = "*?["


def glob_base(pattern: str) -> Path:
    """The leading run of path components in `pattern` containing no wildcard.

    Everything below this is what the glob itself selected, so it is exactly
    the part that distinguishes one match from another and must survive into
    the run name.
    """
    parts = Path(pattern).parts
    for i, part in enumerate(parts):
        if any(ch in part for ch in WILDCARD):
            return Path(*parts[:i])
    return Path(*parts[:-1])  # no wildcard: anchor on the file's directory


def run_name(pattern: str, fpath: str) -> Path:
    base = glob_base(pattern)
    path = Path(fpath)
    try:
        rel = path.relative_to(base)
    except ValueError:
        logger.warning(
            f"{fpath!r} is not under the glob base {str(base)!r}; "
            f"naming it by filename alone, which may not be unique"
        )
        rel = Path(path.name)
    return rel.with_suffix("")


@dataclass(frozen=True, slots=True)
class InputFile:
    """One file an ``[input.<name>]`` glob matched."""

    #: The input's kind, the first of its ``arguments``; passed to the program.
    kind: str
    #: The matched path, as the glob returned it.
    file: str
    #: The run name: the path relative to the glob's base, without suffix.
    name: Path


def expand_input_args(raw_args: list[str]) -> Iterator[InputFile]:
    kind = raw_args[0]
    pattern = next((a[len("path|") :] for a in raw_args[1:] if a.startswith("path|")), None)
    if pattern is None:
        raise ScutError(f"Arguments {raw_args} do not have any path segments")
    # glob.glob, not Path.glob: the pattern is the user's, and may be absolute.
    matches = sorted(glob.glob(pattern, recursive=True))  # noqa: PTH207 -- see above
    logger.debug(f"pattern {pattern!r} matched {len(matches)} file(s)")
    if not matches:
        logger.warning(f"pattern {pattern!r} matched 0 files — check the path substitution")
    for f in matches:
        yield InputFile(kind=kind, file=f, name=run_name(pattern, f))


def factor_combinations(
    factors: dict[str, list[FactorValue]],
) -> list[dict[str, FactorValue]]:
    """Cartesian product, rightmost factor fastest.  No factors -> one empty combo."""
    if not factors:
        return [{}]
    names = list(factors)
    return [
        dict(zip(names, values, strict=True))
        for values in itertools.product(*(factors[n] for n in names))
    ]


def variant_slug(combo: dict[str, Any]) -> str:
    """``master=bnc+minimise=maxsat`` -- greppable, shell-safe, and it says what
    the cell *is* rather than making the reader decode a positional code."""
    return "+".join(f"{k}={v}" for k, v in combo.items())


def _resolve(tokens: list[str], values: dict[str, Any], factors: dict[str, Factor]) -> list[str]:
    """`tokens` for one task: a token that is exactly ``${f}`` for a table
    factor `f` becomes that level's tokens (maybe none); every other token is
    substituted in place.  `config.validate` has refused a table factor inside
    a larger token, and a level's tokens are final, so they are not substituted.

    Only the names in `values` are filled; any other ``$`` text is left as it
    is. The tokens have already been through the config pass, which refused
    every unknown ``${name}`` and turned each ``$$`` into ``$``. So any other
    ``${...}`` or ``$`` here is what the user escaped, and reading it again
    would undo the escape (``$${HOME}`` would fail as an unknown name)."""

    def one(m: re.Match[str]) -> str:
        name = m.group("braced")
        return str(values[name]) if name in values else m.group()

    tables = {n: f for n, f in factors.items() if isinstance(f, TableFactor)}
    out: list[str] = []
    for tok in tokens:
        spliced = next((n for n in tables if tok == f"${{{n}}}"), None)
        if spliced is not None:
            out.extend(tables[spliced].tokens[values[spliced]])
            continue
        out.append(PLACEHOLDER.sub(one, tok))
    return out


def build_tasks(cfg: Config, experiments_folder: Path) -> tuple[list[Task], int]:
    """-> (tasks, variants_per_instance).

    ``variants_per_instance`` is the size of one input's block of adjacent
    tasks; ``submit`` keeps array chunks a multiple of it so an input's arms are
    never split across two job arrays.
    """
    combos = factor_combinations(cfg.levels())
    programs = list(cfg.programs.items())

    # Globbing sits outside the variant loop: each pattern is expanded once
    # rather than once per variant, and the expansions must agree for the arms
    # to pair up at all.
    inputs = [(iname, list(expand_input_args(args))) for iname, args in cfg.inputs.items()]

    tasks: list[Task] = []
    claimed_by: dict[str, str] = {}

    for iname, matches in inputs:
        for match in matches:
            kind, fpath, name = match.kind, match.file, match.name
            for pname, spec in programs:
                for combo in combos:
                    slug = variant_slug(combo)
                    task_id = "/".join(x for x in (pname, slug, iname, str(name)) if x)
                    if task_id in claimed_by:
                        raise ScutError(
                            f"task id {task_id!r} is claimed by two inputs:\n"
                            f"  {claimed_by[task_id]}\n  {fpath}\n"
                            f"run names must be unique; narrow the fixed prefix of the "
                            f"glob in [input.{iname}] so the differing directories are "
                            f"matched rather than hard-coded"
                        )
                    claimed_by[task_id] = fpath

                    values = {**combo, "input": fpath, "kind": kind, "name": str(name)}
                    command = _resolve(spec.command, values, cfg.factors)
                    # An explicit ${input} wins; otherwise the input's kind and
                    # path are appended, which is the contract every existing
                    # experiment program was written against.
                    if not any("${input}" in t or "$input" in t for t in spec.command):
                        command = [*command, kind, fpath]

                    parts = [pname] + ([slug] if slug else []) + [iname, str(name)]
                    task: Task = {
                        "id": task_id,
                        "program": pname,
                        "factors": combo,
                        "command": command,
                        "parser": spec.parser,
                        "redirect": spec.redirect,
                        "output_envs": spec.output_envs,
                        "kind": kind,
                        "file": fpath,
                        "run_dir": str(experiments_folder.joinpath(*parts)),
                        "status": "pending",
                        "slurm_job_id": None,
                    }
                    # Only when declared, so a campaign without products
                    # writes exactly the tasks.json it always did.
                    if spec.products:
                        task["products"] = spec.products
                    tasks.append(task)

    if not tasks:
        raise ScutError("expansion produced 0 tasks — check your -D values and glob patterns")
    return tasks, len(programs) * len(combos)


#: The oldest Python the wrapper (and so every parser) supports.  DelftBlue's
#: system python3 is 3.6; a `module load`-ed one is expected first on PATH.
WRAPPER_FLOOR = (3, 9)


def wrapper_invocation() -> WrapperInvocation:
    """How the array will start the wrapper, resolved once at build time.

    The wrapper runs under a **system** ``python3``, not the tool's own venv
    and not the experiment's: it is stdlib-only precisely so that it can, and
    a batch job should not have to have scut's environment active to run its
    own program.  Resolving it here (rather than at submit time) means
    ``tasks.json`` records which interpreter and which wrapper file a campaign
    actually used.
    """
    python = _system_python3()
    return {
        "wrapper_python": python,
        "wrapper_path": str(Path(__file__).with_name("wrap.py")),
        "wrapper_python_version": ".".join(map(str, probe_python(python))),
    }


def probe_python(python: str) -> tuple[int, ...]:
    """`python`'s version; refuses one the wrapper cannot run under.

    Checked at build time because the alternative is finding out on the
    compute node, as every task of the array failing at once.
    """
    remedy = (
        f"put a Python >= {'.'.join(map(str, WRAPPER_FLOOR))} first on PATH before "
        f"`scut build`, e.g. `module load python` on a cluster"
    )
    version = python_version(python)
    if not version:
        raise Refusal(f"could not run {python} to check its version", remedy)
    if version < WRAPPER_FLOOR:
        raise Refusal(
            f"{python} is Python {'.'.join(map(str, version))}, which the wrapper "
            f"(and your parser) cannot run under",
            remedy,
        )
    return version


def python_version(python: str, timeout: float | None = None) -> tuple[int, ...]:
    """`python`'s version, or ``()`` if it could not be run or did not answer."""
    try:
        r = subprocess.run(
            [python, "-c", "import sys; print(*sys.version_info[:3])"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        return tuple(int(x) for x in r.stdout.split())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ()


def _system_python3() -> str:
    """A python3 that is *not* the currently-active virtualenv's.

    ``shutil.which`` alone is wrong here: scut is normally invoked through
    ``uv run`` or a tool venv, which puts its own ``bin`` first on PATH, so the
    obvious lookup returns the very interpreter we are trying not to depend on.
    A batch job that inherits it breaks the moment that venv is rebuilt,
    relocated, or simply not on the node.
    """
    venv = Path(sys.prefix).resolve()
    for path_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not path_dir:
            continue
        candidate = Path(path_dir) / "python3"
        try:
            # Compare where the *entry* lives, not where it points: a venv's
            # python3 is typically a symlink to the system interpreter, so
            # resolving first would make every venv look like /usr/bin.
            if Path(path_dir).resolve().is_relative_to(venv):
                continue
        except (OSError, ValueError):
            continue
        if os.access(candidate, os.X_OK):
            return str(candidate)
    logger.warning(
        "no system python3 found outside the active environment; "
        "falling back to sys.executable, which a compute node may "
        "not have"
    )
    return sys.executable


def task_argv(
    task: Task,
    wrapper: WrapperInvocation | TasksFile,
    checks: NodeChecks | None = None,
    *,
    nice: int | None = None,
) -> list[str]:
    """The exact argv the array runs for `task`; with `checks`, the wrapper
    halts the campaign when an expected file changed (see `scut.halt`)."""
    argv = [wrapper["wrapper_python"], wrapper["wrapper_path"], "run"]
    if nice is not None:
        argv += ["--nice", str(nice)]
    parser = task.get("parser")
    if parser:
        argv += ["--parser", parser]
    if task.get("redirect", True):
        argv += ["--redir"]
    if task.get("output_envs"):
        argv += ["--output-envs"]
    for product in task.get("products", []):
        argv += ["--product", product]
    if checks is not None:
        argv += ["--halt-file", str(checks.halt_file), "--task-id", task["id"]]
        for e in checks.expected:
            argv += ["--expect-file", e.name, str(e.path), e.sha256]
    return [*argv, "--", *list(task["command"])]


def status_counts(data: TasksFile) -> dict[str, int]:
    counts: dict[str, int] = {}
    for t in data["tasks"]:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    return counts


def status(
    tasks_path: Path,
    json_out: bool = False,
    *,
    live: dict[str, Any] | None = None,
    live_lines: list[str] | None = None,
    in_flight: Set[str] = frozenset(),
) -> int:
    """`live`/`live_lines`: what `scut.snapshot` adds, to the JSON and to the text.
    The JSON keys this has always printed come first and keep their meaning."""
    from . import abort, alerts, halt, postprocess, products

    data = products.read_campaign(tasks_path)
    halted = halt.read(tasks_path)
    aborted = abort.read(tasks_path)
    muted = alerts.is_muted(tasks_path)
    # Read-only: a finished Slurm task shows as finished here, but only
    # `submit` (under the lock) writes that back.
    products.reconcile(data, in_flight)
    counts = status_counts(data)
    total = len(data["tasks"])
    declares = any(t.get("products") for t in data["tasks"])
    produced = sum(1 for t in data["tasks"] if products.is_produced(t)) if declares else None
    hook = postprocess.status(data, tasks_path)
    if json_out:
        print(
            json.dumps(
                {
                    "tasks_path": str(tasks_path),
                    "total": total,
                    "counts": counts,
                    "produced": produced,
                    "halted": halted.to_json() if halted else None,
                    "aborted": aborted.to_json() if aborted else None,
                    "muted": muted,
                    "postprocess": hook.to_json(),
                    **(live or {}),
                },
                indent=2,
            )
        )
        return 0
    print(
        f"{tasks_path}  ({total} tasks, "
        f"{data.get('variants_per_instance', '?')} variants per input, {hook.line()})"
    )
    for k in sorted(counts):
        print(f"  {k:12s} {counts[k]:6d}")
    if declares:
        print(f"  {'produced':12s} {produced:6d}")
    if muted:
        print("  alerts are muted: recorded, not pushed (`scut alerts unmute`)")
    if live_lines:
        print("now:")
        for line in live_lines:
            print(f"  {line}")
    if aborted is not None:
        print(f"\n{tasks_path.parent.name} was {aborted.describe()}")
        print(f"  {abort.REMEDY}")
    if halted is not None:
        print(f"\n{tasks_path.parent.name} is {halted.describe()}")
        print(f"  remedy: {halt.REMEDY}")
    return 0
