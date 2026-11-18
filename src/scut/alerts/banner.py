"""The banner: the pull side of alerts, shown by every command."""

from __future__ import annotations

from pathlib import Path

from . import delivery, store
from .emitters import schedule_ended
from .kinds import Severity

BANNER_SUBJECTS = 3


def check_schedules() -> None:
    """Emit the schedule alerts that nobody records: ``lost``, and a timer that
    never fired.  Only on a machine without Slurm, the only kind that runs them."""
    from scut import host, systemd

    if host.has_slurm():
        return
    for ended in systemd.ended_unrecorded():
        schedule_ended(ended, Path(ended["tasks_path"]))


def banner() -> list[str]:
    """The lines to show on stderr after a command; acknowledges the ``info`` ones.

    Warnings and errors stay until acknowledged with ``scut alerts ack``;
    ``info`` (a campaign that finished cleanly) is news once, then done.
    Muted alerts are not shown (``scut alerts`` lists them); a muted ``info``
    one is acknowledged all the same, so that it does not linger there.
    """
    check_schedules()
    delivery.retry_pushes()
    pending = store.unacknowledged()
    news = [a for a in pending if a.severity <= Severity.INFO]
    serious = [a for a in pending if a.severity >= Severity.WARNING and not a.muted]
    lines = [f"scut: {a.subject}" for a in news if not a.muted]
    if serious:
        lines.append(f"scut: {len(serious)} unacknowledged alert(s):")
        lines += [f"  {a.severity.label:<7s} {a.subject}" for a in serious[-BANNER_SUBJECTS:]]
        if len(serious) > BANNER_SUBJECTS:
            lines.append(f"  ... and {len(serious) - BANNER_SUBJECTS} older")
        lines.append("  `scut alerts` lists them; `scut alerts ack ID` or `--all` clears them")
    if news:
        store.ack([a.id for a in news])
    return lines
