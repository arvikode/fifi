"""Tests for voice-lock validation over recorded clips."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np
import pytest

from fifi import cli
from fifi.audio.voice_gate import validate_voice_lock


class _FakeVerifier:
    """Stand-in for SpeakerVerifier so tests never load the ONNX model."""

    def __init__(self) -> None:
        self._enrolled = False
        self._samples = 0

    @property
    def is_enrolled(self) -> bool:
        return self._enrolled

    @property
    def sample_count(self) -> int:
        return self._samples

    def enroll(self, pcm_f32: np.ndarray, sample_rate: int = 16000) -> bool:
        self._enrolled = True
        self._samples += 1
        return True

    def verify(
        self, pcm_f32: np.ndarray, *, sample_rate: int = 16000, min_similarity: float = 0.45
    ) -> tuple[bool, float]:
        return True, 0.9


def _write_wav(path: Path, *, seconds: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = np.zeros(int(16000 * seconds), dtype=np.int16).tobytes()
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(samples)


def test_no_clips_reports_skipped(tmp_path: Path) -> None:
    report = validate_voice_lock(_FakeVerifier(), tmp_path)  # type: ignore[arg-type]
    assert not report.available
    assert "no user_*.wav clips found" in report.render()
    assert report.pass_rate == 0.0


def test_clips_are_enrolled_and_scored(tmp_path: Path) -> None:
    _write_wav(tmp_path / "s1" / "user_0001.wav")
    _write_wav(tmp_path / "s1" / "user_0002.wav")
    verifier = _FakeVerifier()
    report = validate_voice_lock(verifier, tmp_path)  # type: ignore[arg-type]
    assert report.clips_found == 2
    assert report.clips_scored == 2
    assert report.owner_matches == 2
    assert report.pass_rate == 1.0
    assert "PASS" in report.render()
    assert verifier.is_enrolled


def test_short_or_broken_clips_are_skipped(tmp_path: Path) -> None:
    _write_wav(tmp_path / "user_0001.wav", seconds=0.1)
    (tmp_path / "user_0002.wav").write_bytes(b"not a wav")
    report = validate_voice_lock(_FakeVerifier(), tmp_path)  # type: ignore[arg-type]
    assert report.clips_found == 2
    assert report.clips_scored == 0
    assert "none were scorable" in report.render()


def test_cli_voice_check_handles_missing_recordings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("fifi.audio.speaker.SpeakerVerifier", _FakeVerifier)
    assert cli.main(["voice-check", "--recordings-dir", str(tmp_path)]) == 0
    assert "skipped" in capsys.readouterr().out
