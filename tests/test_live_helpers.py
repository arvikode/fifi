"""Tests for Gemini Live reply de-duplication and verification directives."""

from __future__ import annotations

from fifi.live.gemini_live import (
    _acknowledges_failure,
    _claims_success,
    _is_duplicate_reply,
    _looks_like_failure,
    _normalize_reply,
    _should_suppress_reply,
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


def test_paraphrase_after_no_new_action_is_suppressed() -> None:
    prompt = "Fill the email."
    prompt_key = _normalize_reply(prompt)
    recent = [(prompt_key, _normalize_reply("I've filled the email."), 100.0)]
    # Different wording, same prompt, and no tool ran since the last reply.
    assert _should_suppress_reply(
        recent, prompt_key, prompt, "The email is ready to send.", 104.0, 0
    )
    # New evidence (a tool action) allows another reply.
    assert not _should_suppress_reply(
        recent, prompt_key, prompt, "The email is ready to send.", 104.0, 1
    )
    # A new user prompt always allows a reply.
    assert not _should_suppress_reply(
        recent, "", "Send it.", "Sending now.", 104.0, 0
    )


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


def test_failure_and_success_classifiers() -> None:
    assert _looks_like_failure("Could not find tab matching 'Gmail'.")
    assert _looks_like_failure("mspaint is still open")
    assert not _looks_like_failure("Clicked Compose.")

    assert _claims_success("I've closed Paint for you.")
    assert _claims_success("The email is filled in.")
    assert not _claims_success("What would you like to do next?")

    assert _acknowledges_failure("I couldn't close Paint.")
    assert _acknowledges_failure("Sorry, that didn't work.")
    assert not _acknowledges_failure("Done, Paint is closed.")
