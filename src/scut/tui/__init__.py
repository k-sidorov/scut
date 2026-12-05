"""Showing a campaign to people: ``scut status --watch`` (`text`), in plain text.

Whatever can be a plain function lives here and is tested without a terminal;
a full-screen viewer, when there is one, only draws it.
"""

#: Seconds between refreshes of ``status --watch`` and ``view``: the default, and
#: the floor.  Here, not in `scut.snapshot`, so ``--help`` can show them without
#: importing it.
DEFAULT_INTERVAL = 60
MIN_INTERVAL = 30
