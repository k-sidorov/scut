"""Writers: a `Document` (`scut.markup`) written out as plain text or HTML.

A writer is a `Writer`, a callable from a document to the string a mail
carries.  Each is set up with whatever it needs before it writes (`Html`
with the colour of its accented paragraphs), and then walks the tree depth first: the
document's blocks in order, each block's cells, each one's spans.  The two
walks have the same shape on purpose, so that reading one explains the other.

`PlainText` is meant to read well in any font, since a mail client may show
plain text in a proportional one: code is in backticks, bold is plain, and a table is a
list, one row per bullet, with each cell named by its column.  Nothing is
hard-wrapped: a run directory is a long path, and a client wraps a
paragraph to its window anyway.

`Terminal` is `PlainText` for a terminal (`scut doctor`), which always has a
fixed-width font: there a table is a table, its columns lined up, which is
easier to scan than a list.  Lining them up is the writer's job; the
document says only which tables there are.

`Html` uses inline styles only, since mail clients drop ``<style>`` blocks
and external sheets, and escapes everything it shows: paths and factor values
come from the user's config, and an alert from a newer scut from anywhere.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from html import escape

from scut.markup import (
    Badge,
    Block,
    Bullets,
    Cell,
    Code,
    Document,
    Paragraph,
    Plain,
    Span,
    Strong,
    Table,
    Tone,
)

Writer = Callable[[Document], str]


@dataclass(frozen=True, slots=True)
class PlainText:
    """A document as plain text, a blank line between blocks."""

    def __call__(self, document: Document) -> str:
        return "\n\n".join(self.block(b) for b in document.blocks) + "\n"

    def block(self, block: Block) -> str:
        match block:
            case Paragraph(spans):
                return self.spans(spans)
            case Table(header, rows):
                return self.table(header, rows)
            case Bullets(items):
                return self.bullets(items)

    def bullets(self, items: tuple[tuple[Paragraph, ...], ...]) -> str:
        """``- `` before an item's first paragraph, its others indented under it."""
        return "\n".join(
            "\n  ".join(["- " + self.spans(first.spans), *(self.spans(p.spans) for p in rest)])
            for first, *rest in items
        )

    def table(self, header: tuple[Cell, ...], rows: tuple[tuple[Cell, ...], ...]) -> str:
        """One bullet per row, its cells named by their column: ``- Node: `cmp1`, number of
        failures: 2``.  Not a pipe table: plain text is not always shown in a fixed-width
        font (Outlook on the web shows it in a proportional one), and a table whose columns
        do not line up is harder to read than a list.  An empty cell is left out."""
        names = [self.spans(h.spans) for h in header]
        # Lower-case after the first, as in a sentence: "Node: ..., number of failures: 2".
        names[1:] = [n[:1].lower() + n[1:] for n in names[1:]]
        return "\n".join(
            "- "
            + ", ".join(
                f"{name}: {cell}"
                for name, cell in zip(names, (self.spans(c.spans) for c in row), strict=True)
                if cell
            )
            for row in rows
        )

    def spans(self, spans: tuple[Span, ...]) -> str:
        return "".join(self.span(s) for s in spans)

    def span(self, span: Span) -> str:
        """Words as they are; plain text has no bold, and only code is marked."""
        match span:
            case Plain(text) | Strong(text):
                return text
            case Code(text):
                return f"`{text}`"
            case Badge(text):
                return f"[{text}]"


@dataclass(frozen=True, slots=True)
class Terminal(PlainText):
    """`PlainText` for a fixed-width font: tables with their columns lined up."""

    def table(self, header: tuple[Cell, ...], rows: tuple[tuple[Cell, ...], ...]) -> str:
        shown = [[self.spans(c.spans) for c in row] for row in (header, *rows)]
        widths = [max(len(row[i]) for row in shown) for i in range(len(header))]
        return "\n".join(
            "  " + "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip()
            for row in shown
        )


#: Code is set apart from the words around it, and broken anywhere rather than
#: widening the mail: a run directory is longer than a phone's screen.
CODE_STYLE = "background: #f2f2f2; padding: 0 3px; border-radius: 3px; overflow-wrap: anywhere"
CELL_STYLE = "border: 1px solid #bbb; padding: 4px 8px; text-align: left"
#: A badge's background, by tone; the first three match an alert's severities.
TONE_COLOUR = {
    Tone.GOOD: "#2e7d32",
    Tone.NEUTRAL: "#546e7a",
    Tone.WARNING: "#ed6c02",
    Tone.MUTED: "#9e9e9e",
}


@dataclass(frozen=True, slots=True)
class Html:
    """A document as an HTML page, an `accent` paragraph beside a bar of colour `accent`."""

    #: A CSS colour, the alert's severity's (`scut.alerts.messages.SEVERITY_COLOUR`).
    accent: str

    def __call__(self, document: Document) -> str:
        body = "".join(self.block(b) for b in document.blocks)
        return (
            f'<html><body style="font-family: sans-serif; line-height: 1.4">{body}</body></html>\n'
        )

    def block(self, block: Block) -> str:
        match block:
            case Paragraph(spans, accent=True):
                style = f"border-left: 4px solid {self.accent}; padding-left: 8px"
                return f'<p style="{style}">{self.spans(spans)}</p>'
            case Paragraph(spans):
                return f"<p>{self.spans(spans)}</p>"
            case Table(header, rows):
                return self.table(header, rows)
            case Bullets(items):
                return self.bullets(items)

    def bullets(self, items: tuple[tuple[Paragraph, ...], ...]) -> str:
        lis = "".join(
            "<li>"
            + "".join(f'<p style="margin: 0">{self.spans(p.spans)}</p>' for p in item)
            + "</li>"
            for item in items
        )
        return f"<ul>{lis}</ul>"

    def table(self, header: tuple[Cell, ...], rows: tuple[tuple[Cell, ...], ...]) -> str:
        head = "".join(
            f'<th style="{CELL_STYLE}; background: #f2f2f2">{self.spans(c.spans)}</th>'
            for c in header
        )
        body = "".join(
            "<tr>"
            + "".join(f'<td style="{CELL_STYLE}">{self.spans(c.spans)}</td>' for c in row)
            + "</tr>"
            for row in rows
        )
        return (
            '<table style="border-collapse: collapse; margin: 0 0 1em 0">'
            f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
        )

    def spans(self, spans: tuple[Span, ...]) -> str:
        return "".join(self.span(s) for s in spans)

    def span(self, span: Span) -> str:
        match span:
            case Plain(text):
                return escape(text)
            case Strong(text):
                return f"<strong>{escape(text)}</strong>"
            case Code(text):
                return f'<code style="{CODE_STYLE}">{escape(text)}</code>'
            case Badge(text, tone):
                style = (
                    f"background: {TONE_COLOUR[tone]}; color: #fff; padding: 0 4px; "
                    "border-radius: 3px"
                )
                return f'<span style="{style}">{escape(text)}</span>'
