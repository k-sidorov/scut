"""The per-user alert store: one JSON file per alert, created, read, acknowledged, pruned.

See the package's docstring for why it is one file per alert, named by the
hash of its key, and why creating one never overwrites.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from scut import clock
from scut.config import Refusal

from .record import Alert

PRUNE_AFTER = timedelta(days=90)


def store_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "scut" / "alerts"


def alert_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def first_time(name: str) -> bool:
    """True once per user for `name`, remembered by a file in the state dir.

    For advice worth giving once, not on every command."""
    marker = store_dir().parent / f"said-{name}"
    if marker.exists():
        return False
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    return True


def create(alert: Alert) -> bool:
    """Write `alert` under its id unless that file exists.  -> whether it was created."""
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    final = d / f"{alert.id}.json"
    tmp = d / f".{alert.id}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(alert.to_json(), indent=2), encoding="utf-8")
    try:
        # A hard link is created atomically and fails if the name is taken,
        # also over NFS; this is what makes two emitters converge on one alert.
        os.link(tmp, final)
    except FileExistsError:
        return False
    finally:
        tmp.unlink()
    return True


def rewrite(alert: Alert) -> None:
    """Replace an existing alert's file, e.g. to acknowledge it."""
    final = store_dir() / f"{alert.id}.json"
    tmp = final.with_name(f".{alert.id}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(alert.to_json(), indent=2), encoding="utf-8")
    tmp.replace(final)


def load_all() -> list[Alert]:
    """Every alert in the store, oldest first.  A file that cannot be read is skipped."""
    out: list[Alert] = []
    d = store_dir()
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        try:
            out.append(Alert.from_json(json.loads(f.read_text())))
        except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError) as e:
            # KeyError and the rest: a record that is not an alert this scut can read.
            logger.debug(f"skipping unreadable alert {f}: {e!r}")
    return sorted(out, key=lambda a: (a.at, a.id))


def unacknowledged() -> list[Alert]:
    return [a for a in load_all() if not a.acked_at]


def find(prefix: str, alerts: list[Alert] | None = None) -> Alert:
    """The one alert whose id starts with `prefix`; refused if not exactly one."""
    matches = [a for a in (load_all() if alerts is None else alerts) if a.id.startswith(prefix)]
    if len(matches) != 1:
        raise Refusal(
            f"{prefix!r} matches {len(matches)} alerts, not one",
            "`scut alerts --all --json` lists every alert with its id",
        )
    return matches[0]


def ack(ids: list[str], *, every: bool = False) -> list[Alert]:
    """Acknowledge alerts by id, or a unique prefix of one; or all of them.

    -> the alerts acknowledged now.  Unknown or ambiguous ids are refused
    before anything is written.
    """
    alerts = load_all()
    if every:
        targets = [a for a in alerts if not a.acked_at]
    else:
        found = [find(prefix, alerts) for prefix in ids]
        targets = [a for a in found if not a.acked_at]
    stamp = clock.iso(clock.now())
    acked = [dataclasses.replace(a, acked_at=stamp) for a in targets]
    for a in acked:
        rewrite(a)
    prune()
    return acked


def prune(current: datetime | None = None) -> int:
    """Remove alerts acknowledged more than `PRUNE_AFTER` ago.  -> how many."""
    cutoff = (current or clock.now()) - PRUNE_AFTER
    removed = 0
    for a in load_all():
        if a.acked_at and datetime.fromisoformat(a.acked_at) < cutoff:
            (store_dir() / f"{a.id}.json").unlink(missing_ok=True)
            removed += 1
    return removed
