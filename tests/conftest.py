"""Shared test setup."""

from __future__ import annotations

import pytest

from scut import host


@pytest.fixture(autouse=True)
def own_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs as if on a machine without Slurm, wherever it really
    runs, so the local-run tests pass on a cluster's login node too.  A test
    of the Slurm side patches `host.has_slurm` back to True itself."""
    monkeypatch.setattr(host, "has_slurm", lambda: False)


@pytest.fixture(autouse=True)
def own_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-user state and config live in a scratch directory: no test reads
    the real alert config, or leaves alerts in the real store."""
    base = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("XDG_STATE_HOME", str(base / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(base / "config"))
    # Not "run by Claude Code" (these tests may well be), and not its real
    # settings: `agents.manual.harness_advice` reads both.
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(base / "claude"))
