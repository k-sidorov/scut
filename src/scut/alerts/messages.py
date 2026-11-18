"""What a push says: a few lines for a notification, more for a mail."""

from __future__ import annotations

from datetime import datetime

from scut import clock
from scut.markup import Code, Document, Paragraph, Plain, Strong

from .record import Alert

#: The same three ntfy shows for its tags (white_check_mark, warning, x).
SEVERITY_EMOJI = {
    "info": "\N{WHITE HEAVY CHECK MARK}",
    "warning": "\N{WARNING SIGN}\N{VARIATION SELECTOR-16}",
    "error": "\N{CROSS MARK}",
}
#: How a mail's opening sentence starts: "Warning about your campaign ...".
SEVERITY_WORD = {"info": "News", "warning": "Warning", "error": "Error"}
#: The colour of the bar beside an HTML mail's opening sentence.
SEVERITY_COLOUR = {"info": "#2e7d32", "warning": "#ed6c02", "error": "#d32f2f"}


def body(alert: Alert) -> str:
    """A few plain lines, for a desktop notification or a webhook: what, where,
    what the kind's detail says (its `lines`), and how to look and to clear it."""
    return "\n".join([_noticed(alert), *_facts(alert), _ack(alert)])


def mail(alert: Alert, *, emoji: bool = False) -> Document:
    """What a mail says: a sentence on what happened to which campaign, the
    detail's `report` (tables of what failed where), and when it was issued
    and how to acknowledge it.  A mail has the room that `body` lacks."""
    start = f"{SEVERITY_EMOJI[alert.severity.label]} " if emoji else ""
    start += SEVERITY_WORD[alert.severity.label]
    occasion = alert.detail.occasion()
    # The lead's opening words are bold: they say what kind of news this is,
    # a heading in all but name.
    if occasion is None:  # a kind this scut does not know: its subject says what it is
        lead = Paragraph.of(Strong(f"{start} from scut"), Plain(f": {alert.subject}"), accent=True)
    elif alert.campaign:
        where = Code(alert.campaign.tasks_path)
        lead = Paragraph.of(
            Strong(f"{start} about your campaign"),
            Plain(" "),
            where,
            Plain(" "),
            *occasion,
            accent=True,
        )
    else:
        lead = Paragraph.of(Strong(f"{start} from scut"), Plain(" "), *occasion, accent=True)
    footer = Paragraph.of(
        Plain(f"This alert was issued on {clock.in_words(datetime.fromisoformat(alert.at))} on "),
        Code(alert.host),
        Plain(". To acknowledge it, run "),
        Code(_ack(alert)),
        Plain("."),
    )
    return Document((lead, *alert.detail.report(alert.campaign), footer))


def _noticed(alert: Alert) -> str:
    return f"{alert.severity.label}: {alert.kind}, noticed {alert.at} on {alert.host}"


def _facts(alert: Alert) -> list[str]:
    lines = []
    if alert.campaign:
        lines.append(f"campaign: {alert.campaign.tasks_path}")
    return lines + alert.detail.lines()


def _ack(alert: Alert) -> str:
    return f"scut alerts ack {alert.id[:12]}"
