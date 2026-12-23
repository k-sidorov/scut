"""Shared test setup."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from scut import host


def _use_scratch_home(patch: pytest.MonkeyPatch, base: Path) -> None:
    """Point everything per-user that scut reads or writes under `base`."""
    patch.setenv("XDG_STATE_HOME", str(base / "state"))
    patch.setenv("XDG_CONFIG_HOME", str(base / "config"))
    # Not "run by Claude Code" (these tests may well be), and not its real
    # settings: `agents.manual.harness_advice` reads both.
    patch.delenv("CLAUDECODE", raising=False)
    patch.setenv("CLAUDE_CONFIG_DIR", str(base / "claude"))


# The fixtures below patch through a `MonkeyPatch` of their own, never the
# `monkeypatch` fixture: a test shares that one, so its `monkeypatch.undo()`
# would lift these patches too, and the rest of the test would write to the
# developer's own alert store and send their notifications.


@pytest.fixture(autouse=True, scope="session")
def scratch_session_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """A floor under `own_home`, for fixtures of a wider scope than one test:
    they are set up before it, and would otherwise see the real home."""
    with pytest.MonkeyPatch.context() as patch:
        _use_scratch_home(patch, tmp_path_factory.mktemp("session-home"))
        yield


@pytest.fixture(autouse=True)
def own_machine() -> Iterator[None]:
    """Every test runs as if on a machine without Slurm, wherever it really
    runs, so the local-run tests pass on a cluster's login node too.  A test
    of the Slurm side patches `host.has_slurm` back to True itself."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(host, "has_slurm", lambda: False)
        yield


@pytest.fixture(autouse=True)
def own_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Per-user state and config live in a scratch directory: no test reads
    the real alert config, or leaves alerts in the real store."""
    with pytest.MonkeyPatch.context() as patch:
        _use_scratch_home(patch, tmp_path_factory.mktemp("home"))
        yield
