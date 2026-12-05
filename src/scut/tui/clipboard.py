"""Whether tmux will pass a copied command on to the terminal.

``scut view`` copies with OSC 52, an escape sequence the *terminal emulator*
turns into a clipboard write.  Over a bare SSH connection nothing in between
needs to cooperate, and nothing can tell us whether the terminal did: there
is no reply to wait for.  tmux is the one link we can ask, and it is the
usual reason a copy silently goes nowhere, so that is all this checks.
"""

from __future__ import annotations

import os
import subprocess


def tmux_hint() -> str | None:
    """What to change when we run inside tmux and it will not forward a copy, else None.

    tmux's ``set-clipboard`` is ``external`` by default: tmux may set the
    clipboard itself, but ignores programs inside it that try.  Only ``on``
    lets them.
    """
    if not os.environ.get("TMUX"):
        return None
    try:
        done = subprocess.run(
            ["tmux", "show-options", "-gv", "set-clipboard"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None  # cannot ask; do not claim a fault
    if done.returncode != 0 or done.stdout.strip() == "on":
        return None
    return "add `set -g set-clipboard on` to ~/.tmux.conf and reload it (docs: Copying)"
