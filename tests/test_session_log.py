"""Tests for console-safe session logging."""

from __future__ import annotations

from pathlib import Path

import pytest

from fifi.core.session_log import SessionLogger


class _Cp1252Stream:
    encoding = "cp1252"

    def __init__(self) -> None:
        self.content = ""

    def write(self, text: str) -> int:
        text.encode(self.encoding)
        self.content += text
        return len(text)

    def flush(self) -> None:
        return None


def test_unencodable_console_characters_are_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    stream = _Cp1252Stream()
    monkeypatch.setattr(sys, "stdout", stream)
    logger = SessionLogger(tmp_path / "session.log")

    logger.log("planner returned 😀")

    assert r"\U0001f600" in stream.content
    assert "😀" in (tmp_path / "session.log").read_text(encoding="utf-8")
