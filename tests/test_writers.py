"""Writers: one `scut.markup.Document`, written as plain text, for a terminal, or as HTML.

What a document holds is tested where it is built (an alert mail in
test_notify.py, the doctor's report in test_doctor.py); how each kind of
block and span looks is tested here.
"""

from __future__ import annotations

from scut.markup import Badge, Bullets, Cell, Document, Paragraph, Plain, Strong, Table, Tone
from scut.writers import TONE_COLOUR, Html, PlainText, Terminal


def _doc(*blocks: Paragraph | Table | Bullets) -> Document:
    return Document(blocks)


def _cells(*texts: str) -> tuple[Cell, ...]:
    return tuple(Cell.of(Plain(t)) for t in texts)


def test_writers_set_apart_the_accented_paragraph_and_bold_only_in_html():
    """Which paragraph is set apart is the tree's to say, not its position's."""
    document = _doc(
        Paragraph.of(Plain("first")),
        Paragraph.of(Strong("Warning"), Plain(" <second>"), accent=True),
    )
    assert PlainText()(document) == "first\n\nWarning <second>\n"
    html = Html(accent="#123456")(document)
    assert "<p>first</p>" in html
    assert (
        '<p style="border-left: 4px solid #123456; padding-left: 8px">'
        "<strong>Warning</strong> &lt;second&gt;</p>"
    ) in html


def test_a_badge_is_bracketed_in_text_and_coloured_by_its_tone_in_html():
    document = _doc(Paragraph.of(Badge("<ok>", Tone.GOOD), Plain(" fine")))
    assert PlainText()(document) == "[<ok>] fine\n"
    html = Html(accent="#000")(document)
    assert f"background: {TONE_COLOUR[Tone.GOOD]}" in html
    assert "&lt;ok&gt;</span> fine" in html
    assert set(TONE_COLOUR) == set(Tone)


def test_bullets_indent_an_items_later_paragraphs_under_its_first():
    document = _doc(
        Bullets(
            (
                (Paragraph.of(Plain("one")), Paragraph.of(Plain("why")), Paragraph.of(Plain("do"))),
                (Paragraph.of(Plain("two")),),
            )
        )
    )
    assert PlainText()(document) == "- one\n  why\n  do\n- two\n"
    html = Html(accent="#000")(document)
    assert '<ul><li><p style="margin: 0">one</p><p style="margin: 0">why</p>' in html
    assert '<li><p style="margin: 0">two</p></li></ul>' in html


def test_a_terminal_lines_up_a_tables_columns():
    """A terminal's font is fixed-width, so a table stays a table there; plain
    text, which a mail client may show in a proportional font, makes it a list."""
    table = Table(_cells("partition", "nodes"), (_cells("compute", "200"), _cells("gpu", "")))
    assert Terminal()(_doc(table)) == "  partition  nodes\n  compute    200\n  gpu\n"
    assert PlainText()(_doc(table)) == "- partition: compute, nodes: 200\n- partition: gpu\n"


def test_a_terminal_writes_everything_else_as_plain_text():
    document = _doc(
        Paragraph.of(Badge("warn", Tone.WARNING), Plain(" x")),
        Bullets(((Paragraph.of(Plain("one")),),)),
    )
    assert Terminal()(document) == PlainText()(document)
