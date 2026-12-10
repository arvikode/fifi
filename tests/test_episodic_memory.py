"""Tests for tier-2 episodic memory."""

from __future__ import annotations

from pathlib import Path

from fifi.core.episodic_memory import EpisodicMemoryStore


def test_remember_and_recent_survive_reopen(tmp_path: Path) -> None:
    path = tmp_path / "episodes.db"
    store = EpisodicMemoryStore(path)
    store.remember("open paint and draw a dog", app="mspaint", outcome="drew dog")
    store.close()

    reopened = EpisodicMemoryStore(path)
    entries = reopened.recent()
    reopened.close()
    assert len(entries) == 1
    assert entries[0].intent == "open paint and draw a dog"
    assert entries[0].app == "mspaint"
    assert entries[0].success


def test_search_ranks_relevant_entries(tmp_path: Path) -> None:
    store = EpisodicMemoryStore(tmp_path / "episodes.db")
    store.remember("compose gmail to oneplus", app="chrome", outcome="typed subject")
    store.remember("draw a circle in paint", app="mspaint", outcome="drew circle")
    store.remember("open youtube and play music", app="chrome", outcome="played")

    results = store.search("gmail email")
    assert results and results[0].intent.startswith("compose gmail")
    assert store.search("")[0].intent.startswith("open youtube")
    store.close()


def test_success_flag_and_pruning(tmp_path: Path) -> None:
    store = EpisodicMemoryStore(tmp_path / "episodes.db", max_entries=2)
    store.remember("one", success=False, outcome="could not close")
    store.remember("two")
    store.remember("three")
    entries = store.recent(limit=10)
    store.close()
    assert [entry.intent for entry in entries] == ["three", "two"]
    assert entries[0].success


def test_forget_removes_entry(tmp_path: Path) -> None:
    store = EpisodicMemoryStore(tmp_path / "episodes.db")
    row_id = store.remember("temporary")
    assert store.forget(row_id)
    assert not store.forget(row_id)
    assert store.recent() == []
    store.close()


def test_credentials_are_redacted_before_storage(tmp_path: Path) -> None:
    store = EpisodicMemoryStore(tmp_path / "episodes.db")
    store.remember("login", actions="password=hunter2 api_key=sk-123")
    entry = store.recent()[0]
    store.close()
    assert "hunter2" not in entry.actions
    assert "sk-123" not in entry.actions
    assert "[redacted]" in entry.actions


def test_render_prompt_context_is_bounded(tmp_path: Path) -> None:
    store = EpisodicMemoryStore(tmp_path / "episodes.db")
    store.remember("open paint", outcome="opened")
    context = store.render_prompt_context("paint", max_chars=200)
    assert context.startswith("RELEVANT PAST EPISODES:")
    assert len(context) <= 200
    assert store.render_prompt_context("zzz-unmatched") == ""
    store.close()
