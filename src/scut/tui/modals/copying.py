"""Sending text to the clipboard from a screen, and saying what happened."""

from __future__ import annotations

from typing import Any

from textual.app import App

from scut.tui import clipboard


def send_to_clipboard(app: App[Any], text: str, what: str) -> None:
    """Copy `text` as an OSC 52 escape sequence, which the terminal may ignore.

    It cannot be detected whether it did (docs/view.rst, "Copying"), so the
    message says what was sent, not that it arrived.  Under tmux, which is the
    usual reason a copy goes nowhere and the one link that can be asked, it
    says what to change instead.
    """
    app.copy_to_clipboard(text)
    hint = clipboard.tmux_hint()
    if hint:
        app.notify(hint, title=f"{what} sent, but tmux will not pass it on", severity="warning")
    else:
        app.notify(f"{what} sent to the terminal's clipboard")
