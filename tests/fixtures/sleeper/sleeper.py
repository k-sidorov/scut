#!/usr/bin/env python3
"""The test program for local and scheduled runs.  Stdlib only.

Sleeps for ``--seconds`` in small steps, logging an ``| EVT `` progress event
per step in loguru's line format (so ``scut.parsers.loguru_evt`` lifts them
out), then exits with the code its input file assigns to its ``--arm``.  On
SIGTERM it logs a ``terminated`` event and exits 143, which lets a test check
that a cut-off run still recorded how far it got.

``--marker-dir`` gets an empty file per run *at start*, so a test can prove a
run never started.
"""

import argparse
import json
import signal
import sys
import time
from datetime import datetime
from pathlib import Path


def evt(payload):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # noqa: DTZ005 -- local, like loguru
    print(f"{ts} | DEBUG    | | EVT {json.dumps(payload)}", file=sys.stderr, flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--seconds", type=float, required=True)
    p.add_argument("--arm", required=True)
    p.add_argument("--marker-dir", type=Path)
    p.add_argument("input", type=Path)
    a = p.parse_args()

    # The handler only notes the signal; the loop below logs it.  A handler
    # that printed could run between print()'s two writes (the text, then the
    # newline), gluing its event onto the end of a progress line, where the
    # parser no longer finds it: seen on CI (test_until_cuts_off_tasks_back_
    # to_pending, Python 3.14), and 3 times in 40 in a stress loop.  Noting
    # is also idempotent, so the second SIGTERM the local runner sends (to the
    # process group, and forwarded by the wrapper) does no harm.
    terminated = []
    signal.signal(signal.SIGTERM, lambda signum, _frame: terminated.append(signum))
    if a.marker_dir:
        a.marker_dir.mkdir(parents=True, exist_ok=True)
        (a.marker_dir / f"{a.input.stem}+{a.arm}").touch()

    code = json.loads(a.input.read_text()).get("exit", {}).get(a.arm, 0)
    evt({"type": "start", "input": a.input.stem, "arm": a.arm})
    deadline = time.monotonic() + a.seconds
    step = 0
    while time.monotonic() < deadline:
        # A signal does not cut the sleep short (PEP 475), so the event comes
        # at most one step, 0.25 s, after the signal: well within any grace.
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        if terminated:
            evt({"type": "terminated", "signal": terminated[0]})
            return 143
        step += 1
        evt({"type": "progress", "step": step})
    evt({"type": "result", "exit": code})
    print(f"{a.input.stem}+{a.arm} done")
    return code


if __name__ == "__main__":
    sys.exit(main())
