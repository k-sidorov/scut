"""Markup: a small document tree, and nothing else, written out by `scut.writers`.

It began as what an alert mail is made of, and `scut doctor` builds its report
from it too.  A mail has room that a desktop notification or a phone's push does not: a
whole sentence about what happened, the nodes that failed, the command to run
next set apart as code.  So what a mail says is built once, as a `Document`
(`scut.alerts.messages.mail`, from each kind's ``occasion`` and ``report``),
and written out by a writer (`scut.writers`): plain text for
``format = "text"`` and the plain part of an HTML mail, HTML for the rest.
This is pandoc's arrangement in miniature: the tree says what each piece *is*
(a paragraph, a table, a bit of code) and never how it looks, so a
writer is free to show a table as a table or as a list, and a new format is a
new writer, not a change to every kind.

The tree, as in HTML:

* a `Document` is a sequence of blocks;
* a block is a `Paragraph`, a `Table` (a header row of `Cell` s, then rows
  of them) or `Bullets` (items of a paragraph or more each); a paragraph
  with `accent` (a mail's lead) is one a writer sets apart, which makes the
  field a one-line stylesheet: the tree says *which*, the writer says *how*;
* a paragraph and a cell each hold spans, and a `Span` is `Plain` words,
  `Strong` ones (the lead's opening, a heading in all but name), `Code`, or a
  `Badge`: a short label with a `Tone` (a doctor's "ok" or "warn"), which,
  like `accent`, says *which* kind of label and leaves *how* to the writer.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class Plain:
    """Words, shown as they are."""

    text: str


@dataclass(frozen=True, slots=True)
class Strong:
    """Words that matter more than those around them: bold, where a format has it."""

    text: str


@dataclass(frozen=True, slots=True)
class Code:
    """A path, a command or a name, set apart from the words around it."""

    text: str


class Tone(StrEnum):
    """What kind of news a `Badge` is; a writer picks how each looks."""

    GOOD = "good"
    NEUTRAL = "neutral"
    WARNING = "warning"
    #: Not news at all: something that could not be found out.
    MUTED = "muted"


@dataclass(frozen=True, slots=True)
class Badge:
    """A short label, such as a verdict, set apart by its `tone`."""

    text: str
    tone: Tone


Span = Plain | Strong | Code | Badge


@dataclass(frozen=True, slots=True)
class Paragraph:
    spans: tuple[Span, ...]
    #: Set apart from the rest, as a mail's lead is; how is the writer's
    #: (`writers.Html` puts a bar of its accent colour beside it).
    accent: bool = False

    @classmethod
    def of(cls, *spans: Span, accent: bool = False) -> Paragraph:
        return cls(spans, accent)


@dataclass(frozen=True, slots=True)
class Cell:
    """One cell of a `Table`; may be empty (no spans)."""

    spans: tuple[Span, ...]

    @classmethod
    def of(cls, *spans: Span) -> Cell:
        return cls(spans)


@dataclass(frozen=True, slots=True)
class Table:
    """A header row, then rows; every row has as many cells as the header."""

    header: tuple[Cell, ...]
    rows: tuple[tuple[Cell, ...], ...]


@dataclass(frozen=True, slots=True)
class Bullets:
    """A list; each item is a paragraph, then any paragraphs that belong to it."""

    items: tuple[tuple[Paragraph, ...], ...]


Block = Paragraph | Table | Bullets


@dataclass(frozen=True, slots=True)
class Document:
    blocks: tuple[Block, ...]
