"""``scut agent-help``: the operating manual for an agent driving scut.

The agent that runs an experiment works in the *experiment's* repository, so it
sees neither this repo's docs nor any notes for agents working *on* scut. What
it always has is the ``scut`` binary, so that is where the instructions live:
they ship as package data and are versioned with the code they describe.

**Onboarding, then chapters** (#43).  One document that grew with every
feature stopped being read past its first screen: harnesses truncate long
output, and agents act on the beginning.  So ``scut agent-help`` prints a short
onboarding page (``onboarding.md``: what scut is, the rules that always hold)
followed by an index keyed by *situation* (what the agent is about to do, or
what just happened), each line naming the chapter to read; ``scut agent-help
<chapter>`` prints one, ``--all`` all of them.  Each chapter is a file in
``chapters/`` whose front matter gives its id, its place in the index and the
situation it is for, so the index is generated from the chapters and cannot
name one that does not exist.  ``tests/test_agent_help.py`` holds every part
to a size budget, so the text cannot grow back unnoticed.

**The project briefing** (`scut.agents.briefing`) ends the onboarding page when run
inside a checkout: the configs there, the campaigns built from them, and what
needs attention.  It is computed, not stored, so it is never in the hash.

``--install-skill`` writes a Claude Code skill that says to run ``scut
agent-help`` first and carries the same situation index, so the agent knows
which chapter to read without asking.  It holds no instructions of its own
beyond that, and it records the hash of the manual it was written from: when
the manual changes, scut reports the skill as stale.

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
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from loguru import logger

from scut import __version__
from scut.config import Refusal

SKILL_MARKER = "<!-- managed by scut"
HERE = Path(__file__).parent

#: The index's headings, in order, by a chapter's ``group``.
GROUPS = {
    "about": "You are about to ...",
    "happened": "Something happened ...",
    "where": "Where are ...",
}


@dataclass(frozen=True, slots=True)
class Chapter:
    """One ``chapters/<id>.md``: its front matter, and its text after it."""

    #: What ``scut agent-help <id>`` takes.
    id: str
    #: Its place in the index, within and across groups.
    order: int
    #: Which heading of the index it is under (a key of `GROUPS`).
    group: str
    #: The index line: what the agent is about to do, or what happened.
    situation: str
    #: One line on what it covers, for ``--json`` and the docs.
    summary: str
    #: The chapter itself, Markdown.
    body: str

    @classmethod
    def read(cls, path: Path) -> Chapter:
        text = path.read_text()
        m = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
        if m is None:
            raise ValueError(f"{path} has no front matter")
        meta = dict(line.split(": ", 1) for line in m[1].splitlines())
        return cls(
            id=meta["id"],
            order=int(meta["order"]),
            group=meta["group"],
            situation=meta["situation"],
            summary=meta["summary"],
            body=text[m.end() :],
        )

    @property
    def command(self) -> str:
        return f"scut agent-help {self.id}"


@cache
def chapters() -> tuple[Chapter, ...]:
    found = [Chapter.read(p) for p in (HERE / "chapters").glob("*.md")]
    return tuple(sorted(found, key=lambda c: (list(GROUPS).index(c.group), c.order)))


def chapter(name: str) -> Chapter:
    for c in chapters():
        if c.id == name:
            return c
    raise Refusal(
        f"there is no agent-help chapter {name!r}",
        f"run `scut agent-help` for the index; chapters: {', '.join(c.id for c in chapters())}",
    )


def onboarding_text() -> str:
    """The static part of the onboarding page: what scut is, and the rules."""
    return (HERE / "onboarding.md").read_text()


def index_table() -> str:
    """The situation-keyed table: each heading of `GROUPS`, then one line per
    chapter, its situation and the command that prints it."""
    width = max(len(c.situation) for c in chapters()) + 4
    lines = []
    for group, heading in GROUPS.items():
        lines.append(heading)
        lines += [f"  {c.situation:<{width}}{c.command}" for c in chapters() if c.group == group]
    return "\n".join(lines)


def index_text() -> str:
    """The index as the onboarding page shows it."""
    return (
        "## What to read when\n\n```\n"
        + index_table()
        + "\n```\n\nRead the chapter before acting, every time: it is short, and it may"
        " differ\nbetween scut versions.\n"
    )


def onboarding() -> str:
    """``scut agent-help``'s page, without the briefing."""
    return onboarding_text() + "\n" + index_text()


def text() -> str:
    """Everything: the onboarding page and every chapter (``--all``)."""
    return onboarding() + "".join("\n" + c.body for c in chapters())


def _text_hash() -> str:
    """Short digest of the manual: the skill is stale when *this* changes.

    Comparing versions instead would nag after every commit on a branch, since
    hatch-vcs gives each one a new version even when the manual is unchanged.
    """
    return hashlib.sha256(text().encode()).hexdigest()[:12]


SKILL_DESCRIPTION = (
    "Use when running, scheduling, submitting, or checking on experiments with the `scut` "
    "CLI (Slurm job arrays or delayed local runs), or when a project has a scut sweep.toml "
    "or experiments/*/tasks.json."
)


def skill() -> str:
    """The Claude Code skill: run the onboarding page, then the chapter for the
    situation.  The index is the generated one, so it names only chapters that
    exist in the scut that wrote it."""
    return f"""---
name: scut
description: {SKILL_DESCRIPTION}
---
{SKILL_MARKER} {__version__} {_text_hash()}; regenerate with `scut agent-help --install-skill` -->

Before operating scut in a session, run `scut agent-help` and follow it: the rules that
always hold, and a briefing on this checkout's configs, campaigns and alerts.

Then, before each step, read the chapter for the situation:

```
{index_table()}
```

The chapters are versioned with the installed scut, and this file names them only; it
carries no instructions of its own, so that it cannot go stale.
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
    from scut import alerts
    from scut.alerts import settings

    config_dir = settings.config_path().parent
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
    path.write_text(skill())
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
