"""agent-help: the onboarding page, its chapters and the skill (#43).

The size limits are constants here on purpose: raising one is a reviewed change,
not drift.  Bytes are checked as well as lines because harnesses cut by
characters.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scut import cli
from scut.agents import manual as agent_help
from scut.config import Refusal

ONBOARDING_MAX_LINES, ONBOARDING_MAX_BYTES = 80, 5_000
CHAPTER_MAX_LINES, CHAPTER_MAX_BYTES = 150, 8_000

SRC = Path(cli.__file__).parents[1]


def test_the_onboarding_page_fits_its_budget():
    page = agent_help.onboarding()
    assert len(page.splitlines()) <= ONBOARDING_MAX_LINES
    assert len(page.encode()) <= ONBOARDING_MAX_BYTES


@pytest.mark.parametrize("chapter", agent_help.chapters(), ids=lambda c: c.id)
def test_each_chapter_fits_its_budget(chapter):
    assert len(chapter.body.splitlines()) <= CHAPTER_MAX_LINES
    assert len(chapter.body.encode()) <= CHAPTER_MAX_BYTES


def test_the_index_names_every_chapter_once_and_nothing_else():
    named = re.findall(r"scut agent-help (\w+)", agent_help.index_text())
    assert sorted(named) == sorted(c.id for c in agent_help.chapters())
    assert len(named) == len(set(named))


def test_all_is_the_onboarding_page_and_every_chapter():
    assert agent_help.text() == agent_help.onboarding() + "".join(
        "\n" + c.body for c in agent_help.chapters()
    )


def test_every_chapter_scut_mentions_exists():
    """Chapters, remedies and messages may point at `scut agent-help <x>`; every
    such x must be a chapter (or the briefing)."""
    ids = {c.id for c in agent_help.chapters()} | {"brief"}
    texts = [p.read_text() for p in SRC.rglob("*.py")] + [agent_help.text()]
    mentioned = {m for t in texts for m in re.findall(r"scut agent-help (?!--)([a-z]+)", t)}
    assert mentioned <= ids, f"no such chapter: {sorted(mentioned - ids)}"


def test_a_chapter_is_printed_alone(capsys):
    assert cli.main(["agent-help", "halts", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["chapter"] == "halts"
    assert out["text"] == agent_help.chapter("halts").body


def test_an_unknown_chapter_is_refused_with_the_index():
    with pytest.raises(Refusal, match="no agent-help chapter"):
        agent_help.chapter("nope")


def test_the_skill_lists_the_chapters_by_situation(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    text = agent_help.install_skill().read_text()
    for c in agent_help.chapters():
        assert f"{c.situation}" in text
        assert c.command in text
