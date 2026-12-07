"""Tests for two-tier persistent UserMemoryStore (safe auto-update vs critical approval)."""

from __future__ import annotations

from pathlib import Path

from fifi.core.memory import UserMemoryStore


def test_safe_auto_updates_and_hard_rules_persist(tmp_path: Path) -> None:
    mem_path = tmp_path / "memory.json"
    store = UserMemoryStore(path=mem_path)

    name_out = store.remember_fact("my name is Alex", explicit=True)
    assert name_out.applied is True
    assert name_out.needs_approval is False
    assert "Alex" in name_out.message

    rule_out = store.add_rule("never repeat my question back to me", explicit=False)
    assert rule_out.applied is True
    assert rule_out.needs_approval is False

    fact_out = store.remember_fact("I prefer concise answers", explicit=False)
    assert fact_out.applied is True

    store.record_topic("Open Chrome and check my inbox")

    reloaded = UserMemoryStore(path=mem_path)
    ctx = reloaded.render_prompt_context()
    assert "Alex" in ctx
    assert "HARD USER RULES:" in ctx
    assert "never repeat my question back to me" in ctx
    assert "User prefer concise answers" in ctx or "concise answers" in ctx
    assert "C: drive only" in ctx


def test_critical_updates_require_explicit_approval_before_saving(tmp_path: Path) -> None:
    mem_path = tmp_path / "memory.json"
    store = UserMemoryStore(path=mem_path)

    # First-time critical domain ('browser') asks approval
    first = store.set_preference("browser", "Chrome", explicit=False)
    assert first.applied is False
    assert first.needs_approval is True
    assert "Chrome" in first.message
    assert store.snapshot().preferences == {}

    # Approve commits Chrome
    approved_msg = store.approve_pending()
    assert approved_msg is not None
    assert store.snapshot().preferences["browser"] == "Chrome"

    # Overwriting an existing preference ('Chrome' -> 'Edge') always asks approval
    overwrite = store.set_preference("browser", "Edge", explicit=True)
    assert overwrite.applied is False
    assert overwrite.needs_approval is True
    assert "Chrome" in overwrite.message and "Edge" in overwrite.message

    # Reject preserves Chrome
    rejected_msg = store.reject_pending()
    assert rejected_msg is not None
    assert store.snapshot().preferences["browser"] == "Chrome"

    # Critical safety/delete rule asks approval even on add_rule
    safety_rule = store.add_rule("always allow delete on temp folder", explicit=True)
    assert safety_rule.applied is False
    assert safety_rule.needs_approval is True
    store.clear_pending()

    # Forgetting everything requires confirmation
    wipe = store.propose_update("forget", "forget", "everything", explicit=True)
    assert wipe.needs_approval is True
    assert store.approve_pending() is not None
    assert store.snapshot().preferences == {}
