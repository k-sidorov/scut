"""The ``scut`` command's entry point: refuse anything but Linux, then run the CLI.

scut relies on POSIX where its invariants live (``fcntl`` locks, process
groups, SIGTERM with a grace period, systemd timers; docs/linux-only.rst says
why each matters).  Started elsewhere it would fail somewhere in the middle,
or worse, run without those guarantees.  So it says so first, before argparse
and before `scut.cli` is imported: that import pulls in `fcntl`, which does
not exist on Windows, and the user would get a traceback instead of a reason.

This module therefore imports nothing from scut at the top, and nothing that
is not available on every platform.
"""

from __future__ import annotations

import sys

#: What to say on the platforms people actually try, keyed by `sys.platform`.
UNSUPPORTED = {
    "win32": (
        "scut runs on Linux only, and will not run on Windows itself: the guarantees "
        "a campaign depends on (a killed run keeps its data, a lock that locks) do not "
        "exist there.\n"
        "  -> run it inside WSL2 (https://learn.microsoft.com/windows/wsl/), or over "
        "ssh on your cluster's login node"
    ),
    "darwin": (
        "scut does not run on macOS yet; support is planned for scut v2 "
        "(https://github.com/k-sidorov/scut/issues/38).\n"
        "  -> until then, run it over ssh on your cluster's login node, or on a "
        "Linux machine"
    ),
}


def refusal(platform: str) -> str | None:
    """Why scut will not start on `platform` (a `sys.platform` value), or None."""
    if platform.startswith("linux"):
        return None
    return UNSUPPORTED.get(platform, f"scut runs on Linux only, not on {platform!r}")


def main(argv: list[str] | None = None) -> int:
    reason = refusal(sys.platform)
    if reason is not None:
        print(f"scut: {reason}", file=sys.stderr)
        return 1
    from scut.cli import main as cli_main  # only after the check: see the docstring

    return cli_main(argv)
