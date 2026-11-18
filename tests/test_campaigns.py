"""The registry of campaigns built on this machine (`scut.campaigns`)."""

from __future__ import annotations

import json
import shutil
import socket
from pathlib import Path

from test_briefing import checkout

from scut import campaigns, cli


def build(root: Path, name: str = "c0.toml") -> Path:
    assert cli.main(["build", name, f"-Droot={root}", "--no-input"]) == 0
    return (root / "experiments" / "latest" / "tasks.json").resolve()


def test_build_records_the_campaign_once_per_tasks_json(tmp_path, monkeypatch):
    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    tasks = build(root)
    (entry,) = campaigns.registered()
    assert entry.tasks_path == str(tasks)
    assert entry.config == str(root / "c0.toml")
    assert entry.host == socket.gethostname()
    assert len(list(campaigns.registry_dir().glob("*.json"))) == 1

    build(root)  # a second campaign of the same config: its own entry
    newest, older = campaigns.registered()
    assert newest.tasks_path != older.tasks_path
    assert newest.built_at >= older.built_at


def test_a_campaign_deleted_here_is_gone_and_another_hosts_is_not(tmp_path, monkeypatch):
    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    build(root)
    (entry,) = campaigns.registered()
    shutil.rmtree(root / "experiments")
    assert entry.gone
    assert campaigns.registered() == []

    elsewhere = campaigns.CampaignRecord.from_json({**entry.to_json(), "host": "m3-login1"})
    assert not elsewhere.gone, "another host's paths mean nothing here"
    state = campaigns.CampaignState.read(elsewhere)
    assert state.counts is None
    assert "on m3-login1" in state.describe()


def test_the_state_comes_from_the_campaign(tmp_path, monkeypatch):
    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    tasks = build(root)
    (entry,) = campaigns.registered()
    state = campaigns.CampaignState.read(entry)
    assert state.counts == {"pending": 2}
    assert not state.halted
    data = json.loads(tasks.read_text())
    data["tasks"][0]["status"] = "done"
    tasks.write_text(json.dumps(data))
    assert campaigns.CampaignState.read(entry).counts == {"done": 1, "pending": 1}


def test_unknown_fields_survive_and_broken_entries_are_skipped(tmp_path, monkeypatch):
    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    build(root)
    (path,) = campaigns.registry_dir().glob("*.json")
    path.write_text(json.dumps({**json.loads(path.read_text()), "from_the_future": 1}))
    (campaigns.registry_dir() / "broken.json").write_text("{not json")
    (entry,) = campaigns.registered()
    assert entry.to_json()["from_the_future"] == 1


def test_an_unwritable_registry_does_not_fail_the_build(tmp_path, monkeypatch):
    root = checkout(tmp_path, 1)
    monkeypatch.chdir(root)
    blocker = campaigns.registry_dir()
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("a file where the directory should be")
    build(root)
    assert campaigns.registered() == []
