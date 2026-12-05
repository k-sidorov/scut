"""Showing a campaign to people: ``scut status --watch`` and ``scut view``.

Only `scut.tui.app` and `scut.tui.modals` import Textual, and only ``scut view`` imports it, so
``scut --help``, ``status --json`` and everything on a compute node stay as
fast as they were, and Textual can stay an optional extra (``scut-cli[tui]``).
Whatever can be a plain function (the text summary, filters, a task's details)
lives outside it and is tested without a terminal.
"""

#: Seconds between refreshes of ``status --watch`` and ``view``: the default, and
#: the floor.  Here, not in `scut.snapshot`, so ``--help`` can show them without
#: importing it.
DEFAULT_INTERVAL = 60
MIN_INTERVAL = 30
