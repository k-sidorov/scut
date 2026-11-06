"""``scut agent-help``: the operating manual for an agent driving scut.

The agent that runs an experiment works in the *experiment's* repository, so it
sees neither this repo's README nor any notes for agents working *on* scut.
What it always has is the ``scut`` binary, so that is where the instructions
live: ``agent_help.md`` ships as package data and is versioned with the code
it describes.

``--install-skill`` writes a deliberately thin Claude Code skill that only says
"run ``scut agent-help``". It carries no instructions of its own, so upgrading
scut can never leave a stale copy behind.

``~/.config/scut`` holds the user's push settings, webhook URLs among them,
which are secrets.  Telling an agent not to touch them works most of the time;
a harness rule that refuses the read works every time it applies.  So when
Claude Code runs ``scut agent-help`` (the first thing its skill does) and the
user's settings have no such rule, the output asks the agent to recommend one
to the user, once per user: the agent may not add it itself, since it is the
user's setting.  A ``Read`` deny rule stops Claude Code's file tools and the
shell commands it recognises (``cat``, ``sed``, ``tee``, redirections); it does
not stop scut, a separate program, from reading its own config.  The sandbox's
``denyRead`` would stop scut too, so it is mentioned, not recommended
(https://code.claude.com/docs/en/permissions, "Read and Edit";
https://code.claude.com/docs/en/sandboxing).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from loguru import logger

from . import __version__
from .config import Refusal

SKILL_MARKER = "<!-- managed by scut"


def text() -> str:
    return Path(__file__).with_name("agent_help.md").read_text()


def _text_hash() -> str:
    """Short digest of agent_help.md: the skill is stale when *this* changes.

    Comparing versions instead would nag after every commit on a branch, since
    hatch-vcs gives each one a new version even when the manual is unchanged.
    """
    return hashlib.sha256(text().encode()).hexdigest()[:12]


SKILL_DESCRIPTION = (
    "Use when running, scheduling, submitting, or checking on experiments with the `scut` "
    "CLI (Slurm job arrays or delayed local runs), or when a project has a scut sweep.toml "
    "or experiments/*/tasks.json."
)

SKILL = f"""---
name: scut
description: {SKILL_DESCRIPTION}
---
{SKILL_MARKER} {__version__} {_text_hash()}; regenerate with `scut agent-help --install-skill` -->

Before operating scut, run `scut agent-help` and follow it.

That text is versioned with the installed scut. This file deliberately carries no
instructions of its own so that it cannot go stale.
"""


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"))


def skill_path() -> Path:
    return claude_dir() / "skills" / "scut" / "SKILL.md"


def harness_advice() -> str | None:
    """What to recommend to the user about keeping agents out of ``~/.config/scut``.

    -> None when not run by Claude Code, when its user settings already deny
    reading that directory, or when this was said before."""
    if os.environ.get("CLAUDECODE") != "1":
        return None
    from . import alerts, notify

    config_dir = notify.config_path().parent
    if _denies_reading(claude_dir() / "settings.json", config_dir):
        return None
    if not alerts.first_time("harness-settings"):
        return None
    home = Path.home()
    shown = f"~/{config_dir.relative_to(home)}" if config_dir.is_relative_to(home) else config_dir
    # In a rule, an absolute path takes two slashes: one alone is relative to ~/.claude.
    ruled = shown if isinstance(shown, str) else f"/{shown}"
    rules = json.dumps([f"Read({ruled}/**)", f"Edit({ruled}/**)"])
    return (
        f"{shown} holds the user's alert settings, webhook URLs among them, which are "
        f"secrets. Recommend that they add these rules to `permissions.deny` in "
        f"{claude_dir() / 'settings.json'}:\n\n    {rules}\n\n"
        f"They stop Claude Code reading or changing that directory, by its file tools and "
        f"by `cat`, `sed` and the like; scut still reads it when it pushes an alert. Do not "
        f"add the rules yourself: they are the user's settings. If they decline, drop it; "
        f"scut says this once."
    )


def _denies_reading(settings: Path, directory: Path) -> bool:
    """Whether `settings` has a ``Read(...)`` deny rule covering all of `directory`.

    Only ``~/`` and ``//`` (absolute) paths ending in ``/**`` are understood; a
    rule written some other way is not recognised, and the advice is given."""
    try:
        deny = json.loads(settings.read_text()).get("permissions", {}).get("deny", [])
    except (OSError, ValueError, AttributeError):
        return False
    for rule in deny if isinstance(deny, list) else []:
        m = re.fullmatch(r"Read\((~/|//)(.*?)/?\*\*\)", rule) if isinstance(rule, str) else None
        if m is None:
            continue
        root = Path.home() if m[1] == "~/" else Path("/")
        if directory.is_relative_to(root / m[2]):
            return True
    return False


def _installed_marker(path: Path) -> tuple[str, str] | None:
    """(version, text hash) from an installed skill; ("", "") if not scut's.

    Skills written before the hash existed carry only a version; their hash is
    "", so they count as stale exactly once.
    """
    if not path.exists():
        return None
    m = re.search(re.escape(SKILL_MARKER) + r" (\S+?)(?: (\w+))?;", path.read_text())
    return (m[1], m[2] or "") if m else ("", "")


def install_skill() -> Path:
    path = skill_path()
    if path.exists() and _installed_marker(path) == ("", ""):
        raise Refusal(
            f"{path} exists and was not written by scut; not overwriting it",
            "move it aside, or merge `scut agent-help` into it by hand",
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SKILL)
    logger.success(f"installed the scut skill at {path}")
    return path


def warn_if_skill_stale() -> None:
    marker = _installed_marker(skill_path())
    if marker and marker[0] and marker[1] != _text_hash():
        logger.warning(
            f"the installed scut skill is from scut {marker[0]}, whose agent "
            f"help differs from this {__version__}'s; refresh it with "
            f"`scut agent-help --install-skill`"
        )
