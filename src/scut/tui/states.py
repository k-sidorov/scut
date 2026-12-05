"""How a task's state is drawn, shared by the table and the details modal."""

from __future__ import annotations

from rich.text import Text

from scut.snapshot.model import TaskView

#: How each effective state is drawn; NO_COLOR is honoured by Textual itself.
STATE_STYLES = {
    "pending": "dim",
    "interrupted": "yellow",
    "submitted": "",
    "queued": "yellow",
    "running": "cyan",
    "done": "green",
    "failed": "bold red",
    "killed": "magenta",
    "missing": "bold red reverse",
    "aborted": "red",
    "reading": "dim italic",
}


def styled_state(v: TaskView) -> Text:
    label = f"{v.state}:{v.detail}" if v.state == "missing" else v.state
    return Text(label, style=STATE_STYLES.get(v.state, ""))
