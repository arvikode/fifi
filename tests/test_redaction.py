"""Tests for log and artifact redaction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fifi.core.recorder import SessionRecorder, default_recordings_root
from fifi.core.redaction import redact_artifact, redact_payload, redact_text
from fifi.core.session_log import SessionLogger, default_session_log_path

_OPENAI_KEY = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2"


def test_redact_text_replaces_key_shapes() -> None:
    cleaned = redact_text(f"Authorization: Bearer {_OPENAI_KEY}")
    assert _OPENAI_KEY not in cleaned
    assert "[redacted-secret]" in cleaned


def test_redact_text_replaces_explicit_secrets() -> None:
    cleaned = redact_text("reach me at aravi@example.com", ["aravi@example.com"])
    assert "aravi@example.com" not in cleaned
    assert "[redacted-vault-value]" in cleaned


def test_redact_payload_is_recursive_and_preserves_types() -> None:
    payload: dict[str, Any] = {
        "detail": f"key={_OPENAI_KEY}",
        "nested": {"items": [1, True, None, f"x {_OPENAI_KEY}"]},
        "count": 3,
    }
    cleaned = redact_payload(payload)
    assert cleaned["count"] == 3
    assert cleaned["nested"]["items"][:3] == [1, True, None]
    assert _OPENAI_KEY not in str(cleaned)


def test_session_logger_redacts_before_writing(tmp_path: Path) -> None:
    log_path = tmp_path / "session.log"
    logger = SessionLogger(path=log_path)
    logger.log(f"provider error with {_OPENAI_KEY}", also_stdout=False)
    written = log_path.read_text(encoding="utf-8")
    assert _OPENAI_KEY not in written
    assert "[redacted-secret]" in written


def test_debug_artifacts_use_local_app_data(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert default_session_log_path() == tmp_path / "fifi" / "logs" / "fifi_session.log"
    assert default_recordings_root() == tmp_path / "fifi" / "logs" / "recordings"


def test_session_recorder_redacts_event_payloads(tmp_path: Path) -> None:
    recorder = SessionRecorder(root_dir=tmp_path, enabled=True)
    recorder.start_session()
    recorder.record_event(
        "action",
        detail=f"used {_OPENAI_KEY}",
        nested={"values": [_OPENAI_KEY]},
    )
    assert recorder.session_dir is not None
    events = (recorder.session_dir / "events.jsonl").read_text(encoding="utf-8")
    assert _OPENAI_KEY not in events
    assert "[redacted-secret]" in events


def test_redact_artifact_rewrites_file(tmp_path: Path) -> None:
    artifact = tmp_path / "old.jsonl"
    artifact.write_text(f'line one\nkey {_OPENAI_KEY}\nline three\n', encoding="utf-8")
    assert redact_artifact(artifact) == 1
    cleaned = artifact.read_text(encoding="utf-8")
    assert _OPENAI_KEY not in cleaned
    assert "line one" in cleaned
    assert redact_artifact(tmp_path / "missing.txt") == 0
