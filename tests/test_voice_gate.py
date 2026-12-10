"""Tests for the owner-only microphone gate and voice-lock enrollment."""

from __future__ import annotations

import wave
from pathlib import Path
from typing import Any

import numpy as np

from fifi.audio.voice_gate import VoiceOwnerGate, enroll_from_recordings


class FakeVerifier:
    def __init__(
        self,
        *,
        enrolled: bool = True,
        results: list[tuple[bool, float]] | None = None,
    ) -> None:
        self.enrolled = enrolled
        self.results = list(results or [(True, 0.9)])
        self.enrolled_audio: list[np.ndarray[Any, Any]] = []

    @property
    def is_enrolled(self) -> bool:
        return self.enrolled

    def verify(
        self,
        pcm: np.ndarray[Any, Any],
        *,
        sample_rate: int = 16000,
        min_similarity: float = 0.45,
    ) -> tuple[bool, float]:
        return self.results.pop(0) if self.results else (True, 0.9)

    def enroll(self, pcm: np.ndarray[Any, Any], sample_rate: int = 16000) -> bool:
        self.enrolled_audio.append(pcm.copy())
        self.enrolled = True
        return True


def _speech_chunk(size: int = 1600) -> np.ndarray[Any, Any]:
    return (np.ones(size, dtype=np.int16) * 4000).astype(np.int16)


def _clock(monkeypatch: Any) -> list[float]:
    now = [100.0]
    monkeypatch.setattr("fifi.audio.voice_gate.time.monotonic", lambda: now[0])
    return now


def test_owner_audio_is_buffered_then_flushed(monkeypatch: Any) -> None:
    _clock(monkeypatch)
    verifier = FakeVerifier(results=[(True, 0.8)])
    gate = VoiceOwnerGate(verifier, window_sec=0.2)

    first = gate.filter(_speech_chunk())
    assert first.size == 1600 and not first.any()

    second = gate.filter(_speech_chunk())
    assert second.size == 3200
    assert second.any()

    # Verified for a few seconds: later chunks pass straight through.
    third = gate.filter(_speech_chunk())
    assert third.size == 1600 and third.any()


def test_non_owner_audio_is_replaced_with_silence(monkeypatch: Any) -> None:
    _clock(monkeypatch)
    verifier = FakeVerifier(results=[(False, 0.1)])
    gate = VoiceOwnerGate(verifier, window_sec=0.2)

    gate.filter(_speech_chunk())
    rejected = gate.filter(_speech_chunk())
    assert rejected.size == 3200
    assert not rejected.any()

    # Inside the reject window the next chunk stays silent.
    still_silent = gate.filter(_speech_chunk())
    assert not still_silent.any()


def test_silence_resets_verification(monkeypatch: Any) -> None:
    clock = _clock(monkeypatch)
    verifier = FakeVerifier(results=[(True, 0.8), (True, 0.8)])
    gate = VoiceOwnerGate(verifier, window_sec=0.2)

    gate.filter(_speech_chunk())
    gate.filter(_speech_chunk())
    assert verifier.results == [(True, 0.8)]

    clock[0] += 1.0
    silence = np.zeros(1600, dtype=np.int16)
    assert gate.filter(silence).size == 1600
    # Verification flag was reset, so the next speech chunk buffers again.
    buffered = gate.filter(_speech_chunk())
    assert not buffered.any()
    flushed = gate.filter(_speech_chunk())
    assert flushed.any()


def test_auto_enrolls_from_live_speech(monkeypatch: Any) -> None:
    _clock(monkeypatch)
    verifier = FakeVerifier(enrolled=False)
    gate = VoiceOwnerGate(verifier, enroll_sec=0.05)

    gate.filter(_speech_chunk())
    gate.filter(_speech_chunk())
    assert verifier.enrolled_audio
    assert verifier.is_enrolled


def test_fails_open_after_max_block(monkeypatch: Any) -> None:
    clock = _clock(monkeypatch)
    verifier = FakeVerifier(results=[(False, 0.1)] * 8)
    logs: list[str] = []
    gate = VoiceOwnerGate(
        verifier,
        window_sec=0.2,
        reject_sec=0.1,
        max_block_sec=0.5,
        log=logs.append,
    )

    for _ in range(4):
        clock[0] += 0.3
        out = gate.filter(_speech_chunk())
    assert out.any()
    assert any("allowing it temporarily" in message for message in logs)


def test_media_mode_can_disable_gate(monkeypatch: Any) -> None:
    _clock(monkeypatch)
    verifier = FakeVerifier(results=[(False, 0.1)])
    gate = VoiceOwnerGate(verifier, window_sec=0.2, enabled=lambda: False)
    out = gate.filter(_speech_chunk())
    assert out.size == 1600 and out.any()


def test_enroll_from_recordings_reads_user_wavs(tmp_path: Path) -> None:
    recordings = tmp_path / "recordings" / "session"
    recordings.mkdir(parents=True)
    pcm = (np.ones(16000, dtype=np.int16) * 2000).tobytes()
    with wave.open(str(recordings / "user_0001.wav"), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(pcm)
    with wave.open(str(recordings / "system_0001.wav"), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(pcm)

    verifier = FakeVerifier(enrolled=False)
    count = enroll_from_recordings(verifier, tmp_path / "recordings")
    assert count == 1
    assert len(verifier.enrolled_audio) == 1


def test_enroll_from_recordings_missing_folder(tmp_path: Path) -> None:
    verifier = FakeVerifier(enrolled=False)
    assert enroll_from_recordings(verifier, tmp_path / "nope") == 0
