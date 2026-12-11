"""Owner-only microphone gate backed by CPU speaker verification.

The gate buffers a short window of speech, asks `SpeakerVerifier` whether it is
the enrolled owner, and only then forwards audio to Gemini Live.  Non-owner
audio is replaced with silence.  It fails open after a bounded rejection period
so a bad voiceprint can never make Fifi permanently deaf.
"""

from __future__ import annotations

import threading
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from fifi.audio.speaker import SpeakerVerifier

_SAMPLE_DTYPE = np.dtype(np.int16)


def _load_user_wav(wav_path: Path) -> NDArray[np.float32] | None:
    """Load one mono 16-bit WAV as 16 kHz float32, or None when unusable."""
    try:
        with wave.open(str(wav_path), "rb") as handle:
            if handle.getsampwidth() != 2 or handle.getnchannels() != 1:
                return None
            rate = handle.getframerate()
            raw = handle.readframes(handle.getnframes())
    except (OSError, wave.Error):
        return None
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if rate != 16000 and samples.size:
        target = max(1, round(samples.size * 16000 / rate))
        samples = np.interp(
            np.linspace(0, samples.size - 1, target),
            np.arange(samples.size),
            samples,
        ).astype(np.float32)
    return samples


def enroll_from_recordings(
    verifier: SpeakerVerifier,
    recordings_root: Path | str,
    *,
    max_clips: int = 60,
    log: Callable[[str], None] | None = None,
) -> int:
    """Enroll the owner from accepted ``user_*.wav`` clips of previous runs.

    Returns the number of clips that contributed to the voiceprint.  Missing
    folders or clips are ignored; the caller can fall back to live enrollment.
    """
    root = Path(recordings_root)
    if not root.is_dir():
        return 0
    enrolled = 0
    for wav_path in sorted(root.rglob("user_*.wav"))[:max_clips]:
        samples = _load_user_wav(wav_path)
        if samples is None or samples.size < 16000 * 0.4:
            continue
        if verifier.enroll(samples, sample_rate=16000):
            enrolled += 1
    if log is not None and enrolled:
        log(f"Enrolled voice lock from {enrolled} past clip(s).")
    return enrolled


@dataclass(frozen=True, slots=True)
class VoiceLockReport:
    """Result of scoring past accepted clips against the voiceprint."""

    clips_found: int = 0
    clips_scored: int = 0
    owner_matches: int = 0
    threshold: float = 0.30

    @property
    def available(self) -> bool:
        """Whether there was anything to validate."""
        return self.clips_found > 0 and self.clips_scored > 0

    @property
    def pass_rate(self) -> float:
        """Fraction of scored clips the verifier accepted as the owner."""
        if not self.clips_scored:
            return 0.0
        return self.owner_matches / float(self.clips_scored)

    def render(self) -> str:
        """One-line human summary that never overstates what was tested."""
        if not self.available:
            if not self.clips_found:
                return "Voice lock validation: no user_*.wav clips found (skipped)."
            return (
                f"Voice lock validation: {self.clips_found} clip(s) found but none "
                "were scorable (skipped)."
            )
        verdict = "PASS" if self.pass_rate >= 0.8 else "ATTENTION"
        return (
            f"Voice lock validation: {verdict} | scored={self.clips_scored}/"
            f"{self.clips_found} matched={self.owner_matches} "
            f"({self.pass_rate:.0%}) threshold={self.threshold:.2f}"
        )


def validate_voice_lock(
    verifier: SpeakerVerifier,
    recordings_root: Path | str,
    *,
    min_similarity: float = 0.30,
    max_clips: int = 60,
    log: Callable[[str], None] | None = None,
) -> VoiceLockReport:
    """Score past accepted clips against the enrolled voiceprint.

    This is a pipeline smoke test, not an impostor benchmark: the same owner
    clips that seed the voiceprint are re-scored, so it validates WAV loading,
    enrollment, and threshold plumbing end to end.  A real accuracy number
    needs clips from other speakers.
    """
    root = Path(recordings_root)
    clips = sorted(root.rglob("user_*.wav"))[:max_clips] if root.is_dir() else []
    if not clips:
        return VoiceLockReport(threshold=min_similarity)
    if not verifier.is_enrolled:
        enrolled = enroll_from_recordings(verifier, root, max_clips=max_clips, log=log)
        if not enrolled:
            return VoiceLockReport(
                clips_found=len(clips), threshold=min_similarity
            )
    matches = 0
    scored = 0
    for clip in clips:
        samples = _load_user_wav(clip)
        if samples is None or samples.size < 16000 * 0.4:
            continue
        ok, _similarity = verifier.verify(
            samples, sample_rate=16000, min_similarity=min_similarity
        )
        scored += 1
        matches += int(ok)
    return VoiceLockReport(len(clips), scored, matches, min_similarity)


class VoiceOwnerGate:
    """Buffers speech until the speaker verifier confirms it is the owner.

    Modes:
        - "always":      Block non-owner audio (silence it).
        - "permissive":  Log non-owner detections but still forward audio.
                         Useful during enrollment / troubleshooting.
        - "off":         Bypass verification entirely.
    """

    def __init__(
        self,
        verifier: SpeakerVerifier,
        *,
        sample_rate: int = 16000,
        speech_rms_threshold: float = 0.0021,
        min_similarity: float = 0.30,
        window_sec: float = 0.55,
        verified_sec: float = 3.0,
        reject_sec: float = 1.0,
        max_block_sec: float = 6.0,
        enroll_sec: float = 2.0,
        mode: str = "always",
        enabled: Callable[[], bool] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._verifier = verifier
        self._sample_rate = sample_rate
        self._speech_rms = speech_rms_threshold
        self._min_similarity = min_similarity
        self._window_samples = max(1, int(sample_rate * window_sec))
        self._verified_sec = verified_sec
        self._reject_sec = reject_sec
        self._max_block_sec = max_block_sec
        self._enroll_samples = max(1, int(sample_rate * enroll_sec))
        self._mode = mode
        self._enabled = enabled or (lambda: True)
        self._log = log or (lambda _message: None)
        self._lock = threading.Lock()
        self._pending: list[NDArray[np.int16]] = []
        self._pending_samples = 0
        self._enroll_buf: list[NDArray[np.int16]] = []
        self._enroll_count = 0
        self._verified_until = 0.0
        self._rejected_until = 0.0
        self._last_voice_at = 0.0
        self._block_since: float | None = None
        self._last_reject_log = 0.0

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self._mode = mode

    def re_enroll(self) -> bool:
        """Clear the saved voiceprint and mark for fresh live enrollment."""
        self._verifier.reset()
        with self._lock:
            self._verified_until = 0.0
            self._enroll_buf.clear()
            self._enroll_count = 0
        self._log("Voice lock: voiceprint cleared; re-enroll from next speech.")
        return True

    def filter(self, chunk: NDArray[np.int16]) -> NDArray[np.int16]:
        """Return audio to send: the chunk, a flushed buffer, or silence."""
        if chunk.size == 0 or not self._enabled():
            return chunk
        with self._lock:
            now = time.monotonic()
            samples = chunk.astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
            if rms >= self._speech_rms:
                self._last_voice_at = now
            if now - self._last_voice_at > 0.7:
                self._pending.clear()
                self._pending_samples = 0
                self._verified_until = 0.0
                self._block_since = None

            if rms < self._speech_rms:
                return chunk

            # Off mode: never block.
            if self._mode == "off":
                return chunk

            if not self._verifier.is_enrolled:
                return self._auto_enroll_locked(chunk, now)
            if now <= self._verified_until:
                return chunk
            if now < self._rejected_until:
                if self._mode == "permissive":
                    return chunk
                return np.zeros(chunk.size, dtype=_SAMPLE_DTYPE)

            self._pending.append(chunk)
            self._pending_samples += chunk.size
            if self._pending_samples < self._window_samples:
                if self._mode == "permissive":
                    return chunk
                return np.zeros(chunk.size, dtype=_SAMPLE_DTYPE)

            buffered = np.concatenate(self._pending)
            self._pending.clear()
            self._pending_samples = 0
            ok, similarity = self._verifier.verify(
                buffered.astype(np.float32) / 32768.0,
                sample_rate=self._sample_rate,
                min_similarity=self._min_similarity,
            )
            if ok:
                self._verified_until = now + self._verified_sec
                self._block_since = None
                return buffered

            self._rejected_until = now + self._reject_sec
            if self._block_since is None:
                self._block_since = now
            if now - self._block_since > self._max_block_sec:
                self._verified_until = now + 1.0
                self._log("Voice lock kept rejecting audio; allowing it temporarily.")
                return buffered
            if now - self._last_reject_log >= 2.0:
                self._last_reject_log = now
                self._log(
                    f"Ignored non-owner audio (similarity={similarity:.2f}, "
                    f"threshold={self._min_similarity:.2f}, mode={self._mode})."
                )
            if self._mode == "permissive":
                return buffered
            return np.zeros(buffered.size, dtype=_SAMPLE_DTYPE)

    def _auto_enroll_locked(
        self, chunk: NDArray[np.int16], now: float
    ) -> NDArray[np.int16]:
        self._enroll_buf.append(chunk)
        self._enroll_count += chunk.size
        if self._enroll_count < self._enroll_samples:
            return chunk
        buffered = np.concatenate(self._enroll_buf)
        self._enroll_buf.clear()
        self._enroll_count = 0
        if self._verifier.enroll(
            buffered.astype(np.float32) / 32768.0, sample_rate=self._sample_rate
        ):
            self._verified_until = now + self._verified_sec
            self._log("Voice lock enrolled the owner from live speech.")
        return chunk
