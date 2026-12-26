"""The ``?`` screen: the keys, as text."""

from __future__ import annotations

from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

HELP = """\
scut view: one campaign, refreshed every {interval:.0f}s (r: now, but squeue is
asked at most every {floor}s whatever you press).

  ↑/↓ PgUp/PgDn   move           Enter   details of the task
  /               filter         Esc     clear the filter / close
  f / F           next/previous state (all, failed, missing, running, ..., aborted)
  t               next tab (Tasks, Nodes, Schedules)
  o               operations on the task: copy its path or command, read a log, archive it
  z               archive every task shown (filter first, archive after)
  l               the task's logs in $PAGER
  s               submit more (`scut submit`), after a confirmation
  c               collect products (`scut collect`), after a form
  A               abort the campaign (`scut abort`): cannot be undone, asks you to type "abort"
  q               quit

Filters: words match the task id; key=glob matches a field:
  arm=solve/seed=1   seed=1   set=hard   run=i00*   node=gpu-*
  state=failed|killed   program=solve   input=hard/i00*

Nothing here is saved: quit and reopen whenever.
"""


class HelpScreen(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape,q,question_mark", "dismiss", "close")]

    def __init__(self, body: str) -> None:
        super().__init__()
        self.body = body

    def compose(self) -> ComposeResult:
        yield VerticalScroll(Static(self.body), id="dialog")
