"""The campaigns built on this machine: a per-user registry, and what each is at.

A campaign's own record is its numbered directory (``tasks.json`` and the run
dirs), and that usually lives outside the repository it was built from, on
``/scratch`` or under an ``experiment_root`` of its own.  So nothing can find
"the campaigns of this project" by walking the project.  ``scut build`` therefore
adds each campaign it writes to a registry in the user's state directory,
``$XDG_STATE_HOME/scut/campaigns/`` (by default ``~/.local/state/scut/campaigns/``),
and anything that wants to list campaigns reads it: ``scut agent-help``'s
briefing today, a human-facing view later.

Design choices, the same as the alert store's (`scut.alerts`):

* **One file per campaign**, named by a hash of its ``tasks.json`` path, written
  whole and renamed into place.  The home directory is NFS on a cluster, where
  a rename is atomic and concurrent appends to a shared file are not; a
  corrupted entry costs that one campaign's listing.
* **Never in the way.**  A registry that cannot be written is a warning;
  ``build`` goes on.  An entry that cannot be read is skipped.
* **It records where, not what.**  The entry holds the paths, the host and the
  time; how far a campaign got is read from the campaign itself each time
  (`CampaignState`), so the two cannot disagree.

Deleting an entry's file forgets the campaign; deleting the campaign on the
host that built it makes `CampaignRecord.gone` true, and readers drop it.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from scut import __version__, clock


def registry_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "scut" / "campaigns"


@dataclass(frozen=True, slots=True)
class CampaignRecord:
    """One campaign in the registry, as ``scut build`` recorded it."""

    #: Where its ``tasks.json`` was written, absolute.
    tasks_path: str
    #: The config it was built from, absolute.
    config: str
    #: The host that built it: its paths mean something there.
    host: str
    #: When, ``clock.iso``.
    built_at: str
    scut_version: str
    #: Fields this scut does not know, kept.
    unknown: dict[str, Any] = field(default_factory=dict)

    @property
    def gone(self) -> bool:
        """Deleted, as far as this host can tell: built here, and not here any
        more.  Another host's campaign is never gone from here, since its paths
        mean nothing on this machine."""
        return self.host == socket.gethostname() and not Path(self.tasks_path).exists()

    def to_json(self) -> dict[str, Any]:
        return {
            **self.unknown,
            "tasks_path": self.tasks_path,
            "config": self.config,
            "host": self.host,
            "built_at": self.built_at,
            "scut_version": self.scut_version,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any]) -> CampaignRecord:
        known = {"tasks_path", "config", "host", "built_at", "scut_version"}
        return cls(
            tasks_path=str(record["tasks_path"]),
            config=str(record["config"]),
            host=str(record.get("host", "")),
            built_at=str(record.get("built_at", "")),
            scut_version=str(record.get("scut_version", "")),
            unknown={k: v for k, v in record.items() if k not in known},
        )


def record(tasks_path: Path, config_path: Path) -> None:
    """Add a campaign ``scut build`` just wrote; never fails the build."""
    entry = CampaignRecord(
        tasks_path=str(tasks_path.resolve()),
        config=str(config_path.resolve()),
        host=socket.gethostname(),
        built_at=clock.iso(clock.now()),
        scut_version=__version__,
    )
    name = hashlib.sha256(entry.tasks_path.encode()).hexdigest()[:16] + ".json"
    try:
        d = registry_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(entry.to_json(), indent=2))
        tmp.replace(d / name)
    except OSError as e:
        logger.warning(f"could not add the campaign to {registry_dir()}: {e}")


def registered() -> list[CampaignRecord]:
    """Every campaign in the registry that is not `gone`, newest first."""
    out = []
    for p in registry_dir().glob("*.json"):
        try:
            entry = CampaignRecord.from_json(json.loads(p.read_text()))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not entry.gone:
            out.append(entry)
    return sorted(out, key=lambda r: r.built_at, reverse=True)


@dataclass(frozen=True, slots=True)
class CampaignState:
    """How far a registered campaign got, read from the campaign itself."""

    record: CampaignRecord
    #: Task counts by status, when this host can read the campaign; None otherwise.
    counts: dict[str, int] | None
    halted: bool

    @classmethod
    def read(cls, entry: CampaignRecord) -> CampaignState:
        """Read-only: the counts are the recorded statuses, as ``tasks.json`` has
        them (``scut status`` also settles finished Slurm tasks on screen)."""
        from scut import halt, tasks

        try:
            data = json.loads(Path(entry.tasks_path).read_text())
            counts = tasks.status_counts(data)
        except (OSError, ValueError, KeyError, TypeError):
            return cls(record=entry, counts=None, halted=False)
        return cls(
            record=entry, counts=counts, halted=halt.read(Path(entry.tasks_path)) is not None
        )

    def describe(self) -> str:
        """One line: the campaign and its counts, or where it lives if not here."""
        where = self.record.tasks_path
        if self.counts is None:
            return f"{where}: on {self.record.host}, built {self.record.built_at}"
        counts = ", ".join(f"{n} {s}" for s, n in sorted(self.counts.items()))
        return f"{where}: {counts}" + ("; HALTED" if self.halted else "")

    def to_json(self) -> dict[str, Any]:
        return {**self.record.to_json(), "counts": self.counts, "halted": self.halted}
