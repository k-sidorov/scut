"""Wall-clock helpers: aware local times, and the ``+2h`` / ``22:00`` / ISO-8601
and ``15m`` notations the CLI accepts for them."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import overload

from .config import Refusal

_DURATION = re.compile(r"(\d+)([smhd])")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def now() -> datetime:
    return datetime.now().astimezone().replace(microsecond=0)


def parse_duration(text: str) -> timedelta:
    """``90m``, ``1h30m``, ``0s``."""
    if not text or _DURATION.sub("", text):
        raise Refusal(
            f"{text!r} is not a duration", "use digits followed by s/m/h/d, e.g. 15m or 1h30m"
        )
    return sum((timedelta(**{_UNITS[u]: int(n)}) for n, u in _DURATION.findall(text)), timedelta())


def parse_when(text: str, base: datetime | None = None) -> datetime:
    """An aware local datetime from ``+2h``, ``22:00`` or an ISO-8601 time.

    Relative times count from `base` (default: now).  ``HH:MM`` is the next
    such wall-clock time *after* `base` -- today if it is still ahead, else
    tomorrow -- which is why every caller echoes the resolved value back.
    """
    base = base or now()
    text = text.strip()
    if text.startswith("+"):
        return base + parse_duration(text[1:])
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if m:
        h, mi, s = int(m[1]), int(m[2]), int(m[3] or 0)
        try:
            t = base.replace(hour=h, minute=mi, second=s, microsecond=0)
        except ValueError:
            raise Refusal(f"{text!r} is not a valid time of day") from None
        return t if t > base else t + timedelta(days=1)
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        raise Refusal(
            f"cannot read {text!r} as a time",
            "use +30s/+90m/+2h/+1d, HH:MM, or ISO-8601 (2026-10-02T22:00)",
        ) from None
    return t.astimezone().replace(microsecond=0)  # naive -> local


@overload
def iso(t: datetime) -> str: ...
@overload
def iso(t: None) -> None: ...
def iso(t: datetime | None) -> str | None:
    return t.isoformat(timespec="seconds") if t else None


#: The month names for `in_words`, not ``%b``: that one follows the locale.
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def in_words(t: datetime) -> str:
    """A time for a sentence: ``Nov 11, 2026 at 08:07:58 (UTC+01)``.

    The offset is kept, not converted: the machine's clock is what its logs show."""
    zone = ""
    offset = t.utcoffset()
    if offset is not None:
        minutes = int(offset.total_seconds()) // 60
        hours, rest = divmod(abs(minutes), 60)
        sign = "-" if minutes < 0 else "+"
        zone = f"{sign}{hours:02d}" + (f":{rest:02d}" if rest else "") if minutes else ""
        zone = f" (UTC{zone})"
    return f"{_MONTHS[t.month - 1]} {t.day}, {t.year} at {t:%H:%M:%S}{zone}"
