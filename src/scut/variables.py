"""``${name}`` values that were typed at a prompt: where they are kept.

Resolution order for every variable a config references, per build::

    -D  ->  stored (typed at an earlier prompt)  ->  prompt (TTY only)  ->  error

Only *typed* values are stored.  A ``-D`` is an explicit, per-invocation
override; writing it back would turn a one-off into a default nobody chose.

They are stored when the build succeeds, and also when it is *refused*
(`Refusal`: a dirty dependency, an extension that would change a task), but
not when it fails with an error (`ScutError`).  An error is what a bad value
produces, such as a glob that matches nothing, so that value is not kept.  A
refusal comes after the values were good enough to get that far; losing all of
them for the one that was wrong would mean retyping every path.  ``--reprompt``
then asks for each stored value again, offering it as the default, so the
operator confirms the good ones and corrects the bad one.

The store is ``<config dir>/.scut/variables.toml``, one table per config file,
so two configs in one directory that both say ``${data}`` cannot pick up each
other's meaning of it.  ``.scut/`` gitignores itself (a ``.gitignore`` holding
``*``, as ``.pytest_cache`` does): the values are machine-specific paths and
must never reach the repository, and the user's own ``.gitignore`` is not ours
to edit.

The danger of a store is that it stops asking.  A dataset moves, a checkout is
cloned elsewhere, and a remembered path quietly feeds the wrong thing into a
six-thousand-task array.  So every recollected value is logged, an absolute
path that no longer resolves is a warning, and ``tasks.json`` records where
each value came from.

The prompt itself is part of the command line, in `scut.cli.prompt`.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from loguru import logger

from .config import ScutError

STORE_DIR = ".scut"
STORE_FILE = "variables.toml"
HEADER = (
    "# Written by scut: values you typed at a `scut build` prompt.\n"
    "# -D overrides these; `scut build --reprompt` asks again, offering these.\n"
)


def store_path(config_path: Path) -> Path:
    return Path(config_path).resolve().parent / STORE_DIR / STORE_FILE


def _store_key(config_path: Path) -> str:
    return Path(config_path).name


def _read_all(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ScutError(f"{path} is not valid TOML ({e}) — fix or delete it") from e


def load_stored(config_path: Path) -> dict[str, str]:
    return dict(_read_all(store_path(config_path)).get(_store_key(config_path), {}))


def save_stored(config_path: Path, new_values: dict[str, str], *, refused: bool = False) -> None:
    """Merge `new_values` into this config's table.  Atomic, self-gitignoring.

    `refused` says the build was refused, which only changes what is logged.
    """
    if not new_values:
        return
    path = store_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# Created by scut: machine-specific values, never commit.\n*\n")

    everything = _read_all(path)
    everything.setdefault(_store_key(config_path), {}).update(new_values)

    # Flat string tables only, so a tiny emitter is enough.  json.dumps of a str
    # is a valid TOML basic string (same escapes), keys included.
    lines = [HEADER]
    for table in sorted(everything):
        lines.append(f"\n[{json.dumps(table)}]\n")
        lines.extend(
            f"{json.dumps(key)} = {json.dumps(str(everything[table][key]))}\n"
            for key in sorted(everything[table])
        )
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)
    names = ", ".join(sorted(new_values))
    if refused:
        logger.info(
            f"remembered {names} in {path} (the build was refused; "
            f"`scut build --reprompt` to correct them)"
        )
    else:
        logger.info(f"remembered {names} in {path}")


def check_recollected(name: str, value: str, source: Path) -> None:
    logger.info(f"using stored {name}={value}  (from {source})")
    expanded = Path(value).expanduser()
    if expanded.is_absolute() and not expanded.exists():
        logger.warning(
            f"stored {name}={value} is an absolute path that does not exist — "
            f"stale? override with -D{name}=... or `--reprompt`"
        )


def normalise(value: str) -> str:
    """``~`` expanded; an existing relative path made absolute, so the stored
    value survives a build from a different working directory."""
    try:
        expanded = Path(value).expanduser()
    except RuntimeError:  # `~name` for no such user: not a path, keep it as typed
        return value
    if value and expanded.exists():  # Path("") is ".", which always exists
        return str(expanded.resolve())
    return value
