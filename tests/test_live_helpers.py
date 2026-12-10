"""Tests for Gemini Live reply de-duplication and verification directives."""

from __future__ import annotations

from fifi.live.gemini_live import (
    _is_duplicate_reply,
    _normalize_reply,
    _verification_directive,
)


def test_normalize_reply_ignores_punctuation_and_case() -> None:
    assert _normalize_reply("I've closed Paint.") == "i ve closed paint"
    assert _normalize_reply("  Done!! ") == "done"


def test_duplicate_reply_detected_within_window() -> None:
    recent = [(_normalize_reply("Close it."), _normalize_reply("I've closed Paint."), 100.0)]
    assert _is_duplicate_reply(recent, "Close it.", "I've closed Paint!", 102.0)
    assert not _is_duplicate_reply(recent, "Close it.", "Paint is still open.", 102.0)
    assert not _is_duplicate_reply(recent, "Open it.", "I've closed Paint.", 102.0)


def test_duplicate_reply_expires() -> None:
    recent = [(_normalize_reply("Close it."), _normalize_reply("I've closed Paint."), 100.0)]
    assert not _is_duplicate_reply(recent, "Close it.", "I've closed Paint.", 120.0)


def test_empty_reply_is_never_a_duplicate() -> None:
    recent = [(_normalize_reply("x"), _normalize_reply(""), 100.0)]
    assert not _is_duplicate_reply(recent, "x", "", 101.0)


def test_verification_directive_only_on_failure_markers() -> None:
    assert _verification_directive("Clicked Save.") == ""
    for text in (
        "[WARN: Screen pixels look unchanged]",
        "Could not find tab matching 'Gmail'.",
        "mspaint is still open",
        "Failed typing into active window.",
        "No open Chrome tab matched",
    ):
        directive = _verification_directive(text)
        assert "did NOT succeed" in directive
        assert "Do not claim success" in directive
