"""Thermal-safe two-stage voice pipeline: idle wake-word/VAD gate -> smart-endpointing STT."""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

import numpy as np
from numpy.typing import NDArray

from fifi.audio.capture import compute_rms
from fifi.audio.noise import FirstOrderHighPass, NoiseProfileTracker, highpass_rumble
from fifi.config import AudioConfig
from fifi.events import (
    AgentState,
    AudioLevelEvent,
    BargeInEvent,
    ErrorEvent,
    EventBus,
    StateChangedEvent,
    TranscriptEvent,
    WakeDetectedEvent,
)
from fifi.providers.base import STTProvider, VADGate, WakeWordProvider
from fifi.providers.wake_phrase import match_wake_phrase, strip_wake_wrappers

if TYPE_CHECKING:
    from fifi.audio.speaker import SpeakerVerifier
    from fifi.core.recorder import SessionRecorder

FrameSource = Callable[[], NDArray[np.int16] | None]
_ENROLL_BYPASS_RE = re.compile(
    r"\b(?:learn|enroll|remember|reset|forget)\s+my\s+voice\b",
    re.IGNORECASE,
)

_DANGLING_TAIL_WORDS: frozenset[str] = frozenset(
    {
        "uh",
        "um",
        "erm",
        "er",
        "ah",
        "hmm",
        "hm",
        "and",
        "or",
        "but",
        "so",
        "then",
        "that",
        "which",
        "who",
        "because",
        "if",
        "when",
        "while",
        "to",
        "for",
        "of",
        "in",
        "on",
        "at",
        "with",
        "from",
        "about",
        "into",
        "onto",
        "the",
        "a",
        "an",
        "my",
        "your",
        "this",
        "these",
        "those",
        "please",
        "can",
        "could",
        "would",
        "will",
        "should",
        "open",
        "search",
        "find",
        "go",
        "navigate",
        "click",
        "type",
        "write",
        "scroll",
        "close",
        "wait",
        "let",
    }
)


_DANGLING_TAIL_PHRASES: tuple[str, ...] = (
    "can you",
    "could you",
    "would you",
    "will you",
    "please can",
    "go to",
    "search for",
)


def looks_incomplete_utterance(text: str) -> bool:
    """Return True when spoken text trails off mid-thought so Fifi waits before cutting off."""
    raw = text.strip()
    if not raw:
        return False
    if raw.endswith(("...", ",", "-", "—")):
        return True
    stripped = raw.rstrip(".!?").strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    if any(lowered.endswith(phrase) for phrase in _DANGLING_TAIL_PHRASES):
        return True
    words = lowered.split()
    if not words:
        return False
    last = words[-1].strip(".,!?\"'")
    return last in _DANGLING_TAIL_WORDS


def normalize_speech_gain(
    pcm: NDArray[np.float32],
    target_peak: float = 0.55,
    max_gain: float = 18.0,
) -> NDArray[np.float32]:
    """Gently boost quiet microphone utterances for Whisper without amplifying pure silence."""
    if pcm.size == 0:
        return pcm
    peak = float(np.max(np.abs(pcm)))
    if peak < 1e-4 or peak >= target_peak:
        return pcm
    gain = min(max_gain, target_peak / peak)
    boosted: NDArray[np.float32] = np.asarray(np.clip(pcm * gain, -1.0, 1.0), dtype=np.float32)
    return boosted


class VoicePipeline:
    """Captures microphone audio and invokes STT only during active speech utterances."""

    def __init__(
        self,
        config: AudioConfig,
        bus: EventBus,
        stt: STTProvider,
        wake_word: WakeWordProvider | None,
        frame_source: FrameSource,
        vad_gate: VADGate | None = None,
        clock: Callable[[], float] = time.monotonic,
        speaker_verifier: SpeakerVerifier | None = None,
        media_peak_fn: Callable[[], float] | None = None,
        on_speaker_rejected: Callable[[str, float, float], None] | None = None,
        recorder: SessionRecorder | None = None,
        tts_echo_check: Callable[[str], bool] | None = None,
    ) -> None:
        self._config = config
        self._bus = bus
        self._stt = stt
        self._wake_word = wake_word
        self._vad_gate = vad_gate
        self._frame_source = frame_source
        self._clock = clock
        self._speaker_verifier = speaker_verifier
        self._media_peak_fn = media_peak_fn
        self._on_speaker_rejected = on_speaker_rejected
        self._recorder = recorder
        self._tts_echo_check = tts_echo_check
        self._last_utterance_pcm: NDArray[np.float32] | None = None
        self._last_meta: dict[str, object] = {}

        self._stop_event = threading.Event()
        self._manual_trigger = threading.Event()
        self._followup_boost = threading.Event()
        self._muted = False
        self._speaking = False
        self._speaking_seq = 0
        self._speaking_started_at = 0.0
        self._post_speak_cooldown_until = 0.0
        self._noise_tracker = NoiseProfileTracker(
            sample_rate=config.sample_rate,
            initial_ambient_rms=max(0.001, config.speech_rms_threshold * 0.45),
        )
        self._hp_filter = FirstOrderHighPass(sample_rate=config.sample_rate, cutoff_hz=85.0)
        self._activation_mode: Literal["wake_word", "continuous", "push_to_talk"] = (
            config.activation_mode
        )
        self._thread: threading.Thread | None = None
        self._state = AgentState.IDLE
        self._interim_busy = threading.Lock()
        self._stt_lock = threading.Lock()
        self._capture_generation = 0

    @property
    def ambient_rms(self) -> float:
        return self._noise_tracker.ambient_rms

    @property
    def last_utterance_pcm(self) -> NDArray[np.float32] | None:
        return self._last_utterance_pcm

    @property
    def state(self) -> AgentState:
        return self._state

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def activation_mode(self) -> Literal["wake_word", "continuous", "push_to_talk"]:
        return self._activation_mode

    def set_muted(self, muted: bool) -> None:
        """Pause or resume microphone processing."""
        self._muted = muted
        if muted:
            self._set_state(AgentState.MUTED, "Microphone muted")
        else:
            self._set_state(AgentState.IDLE, self._idle_hint())

    def set_speaking(self, speaking: bool, *, immediate: bool = False) -> None:
        """Track active TTS playback and allow instant clear on voice barge-in."""
        self._speaking = speaking
        if speaking:
            self._speaking_seq += 1
            self._speaking_started_at = self._clock()
            self._post_speak_cooldown_until = 0.0
        elif immediate:
            self._post_speak_cooldown_until = 0.0
        else:
            self._post_speak_cooldown_until = self._clock() + 0.45

    def set_activation_mode(
        self,
        mode: Literal["wake_word", "continuous", "push_to_talk"],
    ) -> None:
        """Switch between wake-word, continuous VAD, or push-to-talk triggering."""
        self._activation_mode = mode
        if not self._muted and self._state == AgentState.IDLE:
            self._set_state(AgentState.IDLE, self._idle_hint())

    def trigger_listen(self) -> None:
        """Manually wake Fifi (e.g. from global hotkey or overlay click)."""
        if not self._muted:
            self._manual_trigger.set()

    def keep_followup_alive(self) -> None:
        """Keep the follow-up window active cleanly after an interruption/pause."""
        self._followup_boost.set()

    def start(self) -> None:
        """Start the background audio loop thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self.run_loop, name="fifi-audio", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signal the audio loop to stop and wait briefly for exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _wake_label(self) -> str:
        return self._config.wake_word.replace("_", " ").title()

    def _idle_hint(self, followup_active: bool = False) -> str:
        if self._activation_mode == "wake_word":
            if followup_active:
                return "Follow-up ready — speak your next command"
            return f"Say '{self._wake_label()}' or press Ctrl+Shift+Space"
        if self._activation_mode == "continuous":
            return "Continuous VAD active — speak anytime"
        return "Push-to-talk ready — press Ctrl+Shift+Space"

    def _set_state(self, state: AgentState, detail: str = "") -> None:
        self._state = state
        self._bus.publish(StateChangedEvent(state=state, detail=detail))

    def run_loop(self) -> None:
        """Process audio frames until stopped; safe to run synchronously in tests."""
        chunk_sec = self._config.chunk_samples / float(self._config.sample_rate)
        pre_roll_frames = max(1, round(self._config.pre_roll_sec / chunk_sec))
        pre_roll: deque[NDArray[np.int16]] = deque(maxlen=pre_roll_frames)

        capture_mode: Literal["none", "command", "wake_check"] = "none"
        capture_trigger = ""
        speech_seen = False
        utterance_frames: list[NDArray[np.int16]] = []
        capture_started_at = 0.0
        last_speech_at = 0.0
        last_interim_at = 0.0
        followup_until = 0.0
        followup_hint_shown = False
        wake_cooldown_until = 0.0
        oww_buffer: list[NDArray[np.int16]] = []
        pause_checked = False
        cached_partial: tuple[int, str, float, str] | None = None
        barge_pre_roll: deque[NDArray[np.int16]] = deque(maxlen=max(3, pre_roll_frames))
        barge_streak = 0
        speaker_floor = max(self._noise_tracker.ambient_rms, 0.0035)
        media_bleed_rms = 0.0
        seen_speaking_seq = self._speaking_seq
        continuous_streak = 0
        frame_tick = 0
        media_peak = 0.0
        last_vad_probe_at = 0.0

        self._set_state(
            AgentState.MUTED if self._muted else AgentState.IDLE,
            "Microphone muted" if self._muted else self._idle_hint(),
        )

        while not self._stop_event.is_set():
            frame = self._frame_source()
            if frame is None:
                continue

            now = self._clock()
            if self._followup_boost.is_set():
                self._followup_boost.clear()
                followup_until = now + max(8.0, self._config.followup_window_sec)
                followup_hint_shown = True
            if self._muted:
                capture_mode = "none"
                self._capture_generation += 1
                utterance_frames.clear()
                pre_roll.clear()
                barge_pre_roll.clear()
                barge_streak = 0
                continuous_streak = 0
                pause_checked = False
                cached_partial = None
                followup_until = 0.0
                followup_hint_shown = False
                continue

            if self._speaking:
                capture_mode = "none"
                self._capture_generation += 1
                utterance_frames.clear()
                pre_roll.clear()
                pause_checked = False
                cached_partial = None
                continuous_streak = 0
                if seen_speaking_seq != self._speaking_seq:
                    seen_speaking_seq = self._speaking_seq
                    speaker_floor = max(self._noise_tracker.ambient_rms, 0.0035)

                if not self._config.barge_in_enabled:
                    barge_pre_roll.clear()
                    barge_streak = 0
                    continue

                hp_frame = self._hp_filter.process_int16(frame)
                rms = (
                    float(np.sqrt(np.mean(hp_frame * hp_frame)))
                    if hp_frame.size > 0
                    else compute_rms(frame)
                )
                barge_pre_roll.append(frame)
                if now - self._speaking_started_at < 0.34:
                    if rms < 0.06:
                        speaker_floor = speaker_floor * 0.65 + rms * 0.35
                    barge_streak = 0
                    continue

                if rms < min(0.06, speaker_floor * 1.35):
                    decay = 0.015 if rms < speaker_floor else 0.08
                    speaker_floor = speaker_floor * (1.0 - decay) + rms * decay
                barge_threshold = max(
                    self._config.barge_in_rms_threshold,
                    self._noise_tracker.ambient_rms * 2.2,
                    speaker_floor * 1.55,
                )
                if rms >= barge_threshold:
                    barge_streak += 1
                else:
                    barge_streak = 0

                strong_barge = barge_streak >= 2 and rms >= barge_threshold * 1.25
                if barge_streak >= 3 or strong_barge:
                    keep_tail = min(len(barge_pre_roll), max(barge_streak + 2, 4))
                    recent_barge = list(barge_pre_roll)[-keep_tail:]
                    barge_pcm = np.concatenate(recent_barge).astype(np.float32) / 32768.0
                    vad_barge_pcm = (
                        self._noise_tracker.suppress_stationary_noise(barge_pcm)
                        if self._noise_tracker.is_noisy()
                        else highpass_rumble(barge_pcm, sample_rate=self._config.sample_rate)
                    )
                    vad_ok = True
                    if self._vad_gate is not None:
                        try:
                            vad_ok = self._vad_gate.is_speech(
                                vad_barge_pcm, sample_rate=self._config.sample_rate
                            )
                        except Exception:
                            vad_ok = True
                    if vad_ok:
                        self._speaking = False
                        self._post_speak_cooldown_until = 0.0
                        barge_streak = 0
                        self._bus.publish(BargeInEvent(rms=rms))
                        capture_mode = "command"
                        capture_trigger = "barge_in"
                        speech_seen = True
                        pause_checked = False
                        cached_partial = None
                        utterance_frames = recent_barge
                        barge_pre_roll.clear()
                        capture_started_at = now
                        last_speech_at = now
                        last_interim_at = now
                        self._bus.publish(WakeDetectedEvent(trigger="barge_in", score=1.0))
                        self._set_state(AgentState.LISTENING, "Listening...")
                continue

            barge_pre_roll.clear()
            barge_streak = 0
            if now < self._post_speak_cooldown_until:
                pre_roll.clear()
                continuous_streak = 0
                continue

            hp_frame = self._hp_filter.process_int16(frame)
            rms = (
                float(np.sqrt(np.mean(hp_frame * hp_frame)))
                if hp_frame.size > 0
                else compute_rms(frame)
            )
            frame_tick += 1
            if self._media_peak_fn is not None and frame_tick % 4 == 1:
                try:
                    media_peak = float(self._media_peak_fn())
                except Exception:
                    media_peak = 0.0
            media_playing = media_peak >= 0.015
            if not media_playing and media_bleed_rms > 0.0:
                media_bleed_rms *= 0.85
                if media_bleed_rms < 1e-4:
                    media_bleed_rms = 0.0
            eff_rms_thresh = (
                max(self._config.speech_rms_threshold, self._config.speech_rms_threshold * 1.75)
                if media_playing
                else self._config.speech_rms_threshold
            )
            ambient_rms = self._noise_tracker.ambient_rms
            speech_gate = (
                max(
                    eff_rms_thresh,
                    ambient_rms * 1.55,
                    media_bleed_rms * 1.25 if media_playing else 0.0,
                )
                if capture_mode == "command"
                else eff_rms_thresh
            )
            is_speech = rms >= speech_gate
            self._bus.publish(
                AudioLevelEvent(rms=rms, is_speech=is_speech, ambient_rms=ambient_rms)
            )

            if capture_mode == "none":
                pre_roll.append(frame)
                idle_thresh = max(
                    eff_rms_thresh * (1.05 if not media_playing else 1.0),
                    ambient_rms * (1.55 if media_playing else 1.85),
                    media_bleed_rms * 1.32 if media_playing else 0.0,
                )
                if media_playing and rms < max(eff_rms_thresh * 2.4, media_bleed_rms * 1.45):
                    # Hold learned media bleed across brief 1-2s speech pauses while media plays.
                    media_bleed_rms = 0.985 * media_bleed_rms + 0.015 * min(rms, 0.025)
                if not is_speech or rms < idle_thresh:
                    self._noise_tracker.update(hp_frame, rms)
                    ambient_rms = self._noise_tracker.ambient_rms
                idle_speech = rms >= idle_thresh
                continuous_streak = (continuous_streak + 1) if idle_speech else 0

                if followup_hint_shown and now >= followup_until:
                    followup_hint_shown = False
                    self._set_state(AgentState.IDLE, self._idle_hint(followup_active=False))

                triggered_by = ""
                trigger_score = 1.0

                if self._manual_trigger.is_set():
                    self._manual_trigger.clear()
                    triggered_by = "manual"
                elif self._activation_mode == "continuous" and (
                    continuous_streak >= (3 if media_playing else 2)
                    or (
                        not media_playing
                        and len(pre_roll) >= 2
                        and rms >= max(eff_rms_thresh * 2.2, ambient_rms * 3.0)
                    )
                ):
                    onset_ok = True
                    if self._vad_gate is not None and pre_roll:
                        raw_onset = np.concatenate(list(pre_roll)[-5:]).astype(np.float32) / 32768.0
                        onset_pcm = (
                            self._noise_tracker.suppress_stationary_noise(raw_onset)
                            if self._noise_tracker.is_noisy()
                            else raw_onset
                        )
                        try:
                            onset_ok = self._vad_gate.is_speech(
                                onset_pcm, sample_rate=self._config.sample_rate
                            )
                        except Exception:
                            onset_ok = True
                    if onset_ok:
                        triggered_by = "vad"
                        continuous_streak = 0
                    else:
                        # Non-speech onset (fan/room hum): adapt noise floor without stalling.
                        self._noise_tracker.update(hp_frame, rms)
                        continuous_streak = min(continuous_streak, 1) if idle_speech else 0
                elif self._activation_mode == "wake_word":
                    if now < followup_until and is_speech:
                        triggered_by = "followup"
                    elif (
                        self._config.wake_engine == "openwakeword"
                        and self._wake_word is not None
                        and now >= wake_cooldown_until
                    ):
                        oww_buffer.append(frame)
                        combined = (
                            np.concatenate(oww_buffer) if len(oww_buffer) > 1 else oww_buffer[0]
                        )
                        if combined.size < 1280:
                            continue
                        oww_frame = combined[:1280]
                        leftover = combined[1280:]
                        oww_buffer = [leftover] if leftover.size > 0 else []
                        try:
                            score = self._wake_word.predict(oww_frame)
                        except Exception as exc:  # pragma: no cover - runtime safety net
                            self._bus.publish(ErrorEvent(source="wake_word", message=str(exc)))
                            score = 0.0
                        if score >= self._config.wake_threshold:
                            triggered_by = self._wake_word.wake_word
                            trigger_score = score
                            self._wake_word.reset()
                            oww_buffer.clear()
                            wake_cooldown_until = now + 1.5
                    elif (
                        self._config.wake_engine == "phrase_vad"
                        and is_speech
                        and now >= wake_cooldown_until
                    ):
                        capture_mode = "wake_check"
                        speech_seen = True
                        utterance_frames = list(pre_roll)
                        pre_roll.clear()
                        capture_started_at = now
                        last_speech_at = now
                        last_interim_at = now
                        continue

                if triggered_by:
                    capture_mode = "command"
                    capture_trigger = triggered_by
                    speech_seen = is_speech
                    pause_checked = False
                    cached_partial = None
                    utterance_frames = (
                        list(pre_roll) if triggered_by in {"vad", "followup", "manual"} else []
                    )
                    pre_roll.clear()
                    capture_started_at = now
                    last_speech_at = now
                    last_interim_at = now
                    self._bus.publish(WakeDetectedEvent(trigger=triggered_by, score=trigger_score))
                    self._set_state(AgentState.LISTENING, "Listening...")
                continue

            # Actively capturing either a command or a wake-phrase candidate
            utterance_frames.append(frame)
            if (
                not is_speech
                and capture_mode == "command"
                and self._vad_gate is not None
                and rms >= max(eff_rms_thresh * 0.45, ambient_rms * 1.15)
                and (now - last_vad_probe_at) >= 0.20
            ):
                last_vad_probe_at = now
                raw_tail = np.concatenate(utterance_frames[-8:]).astype(np.float32) / 32768.0
                tail_pcm = (
                    self._noise_tracker.suppress_stationary_noise(raw_tail)
                    if self._noise_tracker.is_noisy()
                    else raw_tail
                )
                try:
                    if self._vad_gate.is_speech(tail_pcm, sample_rate=self._config.sample_rate):
                        is_speech = True
                except Exception:
                    pass
            if is_speech:
                speech_seen = True
                last_speech_at = now
                if capture_mode == "command":
                    pause_checked = False
                    cached_partial = None

            elapsed = now - capture_started_at
            silence_for = now - last_speech_at

            if capture_mode == "wake_check":
                wake_done = (
                    (silence_for >= min(0.55, self._config.silence_timeout_sec))
                    or elapsed >= 4.5
                )
                if not wake_done:
                    continue

                pcm = np.concatenate(utterance_frames).astype(np.float32) / 32768.0
                utterance_frames.clear()
                capture_mode = "none"

                if self._vad_gate is not None:
                    try:
                        if not self._vad_gate.is_speech(pcm, sample_rate=self._config.sample_rate):
                            continue
                    except Exception as exc:  # pragma: no cover - VAD fallback
                        self._bus.publish(ErrorEvent(source="vad", message=str(exc)))

                try:
                    with self._stt_lock:
                        result = self._stt.transcribe(
                            normalize_speech_gain(pcm),
                            sample_rate=self._config.sample_rate,
                        )
                except Exception as exc:
                    self._bus.publish(ErrorEvent(source="stt", message=str(exc)))
                    self._set_state(AgentState.IDLE, self._idle_hint())
                    continue

                matched, remaining_cmd = match_wake_phrase(
                    result.text,
                    self._config.wake_phrases,
                )
                if not matched:
                    self._set_state(AgentState.IDLE, self._idle_hint())
                    continue
                if not self._verify_speaker_for_utterance(
                    pcm, result.text, media_peak=media_peak
                ):
                    self._set_state(AgentState.IDLE, self._idle_hint())
                    continue

                self._record_accepted_clip(pcm, remaining_cmd or result.text, trigger="wake_phrase")
                self._bus.publish(WakeDetectedEvent(trigger=self._config.wake_word, score=1.0))
                if self._config.followup_window_sec > 0:
                    followup_until = self._clock() + self._config.followup_window_sec
                    followup_hint_shown = True

                if remaining_cmd:
                    if looks_incomplete_utterance(remaining_cmd):
                        # Wait patiently in LISTENING if user said "Hey Fifi, open..." and paused!
                        capture_mode = "command"
                        capture_trigger = "barge_in"
                        speech_seen = True
                        pause_checked = True
                        cached_partial = (
                            1,
                            remaining_cmd,
                            result.latency_ms,
                            result.language,
                        )
                        utterance_frames = [(pcm * 32768.0).astype(np.int16)]
                        capture_started_at = self._clock()
                        last_speech_at = capture_started_at
                        last_interim_at = capture_started_at
                        self._bus.publish(
                            TranscriptEvent(
                                text=remaining_cmd,
                                is_final=False,
                                latency_ms=result.latency_ms,
                                language=result.language,
                            )
                        )
                        self._set_state(AgentState.LISTENING, "Listening...")
                        continue
                    self._bus.publish(
                        TranscriptEvent(
                            text=remaining_cmd,
                            is_final=True,
                            latency_ms=result.latency_ms,
                            language=result.language,
                        )
                    )
                    self._set_state(
                        AgentState.IDLE,
                        self._idle_hint(followup_active=self._config.followup_window_sec > 0),
                    )
                else:
                    capture_mode = "command"
                    speech_seen = False
                    pause_checked = False
                    cached_partial = None
                    utterance_frames = []
                    capture_started_at = self._clock()
                    last_speech_at = capture_started_at
                    last_interim_at = capture_started_at
                    self._set_state(AgentState.LISTENING, "Hey Fifi! Listening...")
                continue

            # capture_mode == "command"
            if (
                getattr(self._stt, "supports_streaming_interim", True)
                and self._config.interim_interval_sec > 0
                and speech_seen
                and elapsed >= 0.45
                and (now - last_interim_at) >= self._config.interim_interval_sec
                and silence_for < self._config.silence_timeout_sec
            ):
                last_interim_at = now
                if self._clock is time.monotonic:
                    self._emit_interim_async(list(utterance_frames), self._capture_generation)
                else:
                    self._emit_transcription(utterance_frames, is_final=False)

            supports_interim = getattr(self._stt, "supports_streaming_interim", True)
            base_pause = self._config.silence_timeout_sec
            ext_pause = max(base_pause, self._config.extended_silence_timeout_sec)

            # Patient mid-sentence endpointing for streaming STT: if user pauses after a
            # dangling phrase, show interim words and hold LISTENING until ext_pause.
            # Slow multimodal STT skips synchronous mid-capture stalls so mic frames keep flowing.
            if (
                supports_interim
                and speech_seen
                and not pause_checked
                and silence_for >= base_pause
                and silence_for < ext_pause
                and elapsed < self._config.max_utterance_sec
                and ext_pause > base_pause
            ):
                pause_checked = True
                self._set_state(AgentState.TRANSCRIBING, "Understanding...")
                status, text, latency_ms, language = self._transcribe_command(utterance_frames)
                if status == "re_wake":
                    capture_mode = "command"
                    speech_seen = False
                    pause_checked = False
                    cached_partial = None
                    utterance_frames.clear()
                    capture_started_at = self._clock()
                    last_speech_at = capture_started_at
                    last_interim_at = capture_started_at
                    if self._config.followup_window_sec > 0:
                        followup_until = self._clock() + self._config.followup_window_sec
                        followup_hint_shown = True
                    self._bus.publish(WakeDetectedEvent(trigger=self._config.wake_word, score=1.0))
                    self._set_state(AgentState.LISTENING, "Hey Fifi! Listening...")
                    continue
                if status == "ok" and looks_incomplete_utterance(text):
                    cached_partial = (len(utterance_frames), text, latency_ms, language)
                    self._bus.publish(
                        TranscriptEvent(
                            text=text,
                            is_final=False,
                            latency_ms=latency_ms,
                            language=language,
                        )
                    )
                    self._set_state(AgentState.LISTENING, "Listening...")
                    continue
                # Sentence already looks complete — verify speaker & finalize immediately!
                final_pcm = (
                    np.concatenate(utterance_frames).astype(np.float32) / 32768.0
                    if utterance_frames
                    else np.zeros(0, dtype=np.float32)
                )
                capture_mode = "none"
                self._capture_generation += 1
                utterance_frames.clear()
                cached_partial = None
                had_text = status == "ok" and (
                    final_pcm.size == 0
                    or self._verify_speaker_for_utterance(final_pcm, text, media_peak=media_peak)
                )
                if status == "ok" and not had_text and media_playing and final_pcm.size > 0:
                    bleed_rms = self._active_clip_rms(final_pcm)
                    media_bleed_rms = max(media_bleed_rms, min(0.025, bleed_rms * 1.08))
                if had_text:
                    self._record_accepted_clip(final_pcm, text, trigger=capture_trigger)
                    self._bus.publish(
                        TranscriptEvent(
                            text=text,
                            is_final=True,
                            latency_ms=latency_ms,
                            language=language,
                        )
                    )
                if had_text and self._config.followup_window_sec > 0:
                    followup_until = self._clock() + self._config.followup_window_sec
                    followup_hint_shown = True
                wake_cooldown_until = self._clock() + 0.5
                self._set_state(
                    AgentState.MUTED if self._muted else AgentState.IDLE,
                    "Microphone muted"
                    if self._muted
                    else self._idle_hint(followup_active=(self._clock() < followup_until)),
                )
                continue

            patient_target_pause = (
                base_pause + (0.25 if elapsed >= 2.2 else 0.0)
                if not supports_interim
                else ext_pause
            )
            max_cmd_sec = (
                min(self._config.max_utterance_sec, 6.5)
                if media_playing
                else self._config.max_utterance_sec
            )
            should_finalize = (
                (speech_seen and silence_for >= patient_target_pause)
                or (not speech_seen and elapsed >= max(5.0, base_pause * 5))
                or elapsed >= max_cmd_sec
            )

            if should_finalize:
                capture_mode = "none"
                self._capture_generation += 1
                had_text = False
                re_wake_only = False
                if speech_seen and utterance_frames:
                    final_pcm = np.concatenate(utterance_frames).astype(np.float32) / 32768.0
                    if cached_partial is not None and cached_partial[0] == len(utterance_frames):
                        if self._verify_speaker_for_utterance(
                            final_pcm,
                            cached_partial[1],
                            media_peak=media_peak,
                            force_verify=(capture_trigger == "barge_in"),
                        ):
                            self._record_accepted_clip(
                                final_pcm, cached_partial[1], trigger=capture_trigger
                            )
                            self._bus.publish(
                                TranscriptEvent(
                                    text=cached_partial[1],
                                    is_final=True,
                                    latency_ms=cached_partial[2],
                                    language=cached_partial[3],
                                )
                            )
                            had_text = True
                    else:
                        self._set_state(AgentState.TRANSCRIBING, "Transcribing...")
                        status, text, latency_ms, language = self._transcribe_command(
                            utterance_frames
                        )
                        if status == "re_wake":
                            re_wake_only = True
                        elif (
                            status == "ok"
                            and not (
                                capture_trigger == "barge_in"
                                and self._tts_echo_check is not None
                                and self._tts_echo_check(text)
                            )
                        ):
                            if self._verify_speaker_for_utterance(
                                final_pcm,
                                text,
                                media_peak=media_peak,
                                force_verify=(capture_trigger == "barge_in"),
                            ):
                                self._record_accepted_clip(
                                    final_pcm, text, trigger=capture_trigger
                                )
                                self._bus.publish(
                                    TranscriptEvent(
                                        text=text,
                                        is_final=True,
                                        latency_ms=latency_ms,
                                        language=language,
                                    )
                                )
                                had_text = True
                            elif media_playing and final_pcm.size > 0:
                                bleed_rms = self._active_clip_rms(final_pcm)
                                media_bleed_rms = max(
                                    media_bleed_rms, min(0.025, bleed_rms * 1.08)
                                )
                utterance_frames.clear()
                cached_partial = None
                pause_checked = False
                if re_wake_only:
                    capture_mode = "command"
                    speech_seen = False
                    capture_started_at = self._clock()
                    last_speech_at = capture_started_at
                    last_interim_at = capture_started_at
                    if self._config.followup_window_sec > 0:
                        followup_until = self._clock() + self._config.followup_window_sec
                        followup_hint_shown = True
                    self._bus.publish(WakeDetectedEvent(trigger=self._config.wake_word, score=1.0))
                    self._set_state(AgentState.LISTENING, "Hey Fifi! Listening...")
                    continue
                if had_text and self._config.followup_window_sec > 0:
                    followup_until = self._clock() + self._config.followup_window_sec
                    followup_hint_shown = True
                wake_cooldown_until = self._clock() + 0.5
                self._set_state(
                    AgentState.MUTED if self._muted else AgentState.IDLE,
                    "Microphone muted"
                    if self._muted
                    else self._idle_hint(followup_active=(self._clock() < followup_until)),
                )

    def _record_accepted_clip(
        self, raw_pcm: NDArray[np.float32], text: str, *, trigger: str = ""
    ) -> None:
        if self._recorder is None or raw_pcm.size == 0 or not text.strip():
            return
        cat: Literal["accepted", "barge_in"] = (
            "barge_in" if trigger == "barge_in" else "accepted"
        )
        meta: dict[str, object] = {
            "text": text,
            "trigger": trigger or self._activation_mode,
            "mode": self._activation_mode,
            **self._last_meta,
        }
        self._recorder.record_audio_clip(
            cat, raw_pcm, sample_rate=self._config.sample_rate, meta=meta
        )

    @staticmethod
    def _active_clip_rms(pcm_f32: NDArray[np.float32], chunk_samples: int = 1280) -> float:
        """Measure upper-percentile frame RMS so trailing silence doesn't dilute bleed level."""
        if pcm_f32.size <= 0:
            return 0.0
        n_chunks = pcm_f32.size // chunk_samples
        if n_chunks < 2:
            return float(np.sqrt(np.mean(pcm_f32 * pcm_f32)))
        reshaped = pcm_f32[: n_chunks * chunk_samples].reshape(n_chunks, chunk_samples)
        chunk_rms = np.sqrt(np.mean(reshaped * reshaped, axis=1))
        return float(np.percentile(chunk_rms, 85))

    def _verify_speaker_for_utterance(
        self,
        raw_pcm: NDArray[np.float32],
        text: str,
        *,
        media_peak: float = 0.0,
        force_verify: bool = False,
    ) -> bool:
        if raw_pcm.size > 0:
            self._last_utterance_pcm = raw_pcm
        if (
            self._speaker_verifier is None
            or not self._config.speaker_verify_enabled
            or self._config.speaker_verify_mode == "off"
            or _ENROLL_BYPASS_RE.search(text)
        ):
            self._last_meta["media_peak"] = round(media_peak, 3)
            return True

        live_media = media_peak
        if live_media <= 0.0 and self._media_peak_fn is not None:
            try:
                live_media = float(self._media_peak_fn())
            except Exception:
                live_media = 0.0
        media_playing = live_media >= 0.015

        raw_conf = self._last_meta.get("stt_confidence", 1.0)
        stt_conf = float(raw_conf) if isinstance(raw_conf, (int, float)) else 1.0

        if not self._speaker_verifier.is_enrolled:
            if (
                not media_playing
                and stt_conf >= 0.55
                and raw_pcm.size >= int(self._config.sample_rate * 0.65)
                and float(np.max(np.abs(raw_pcm))) >= 0.018
            ):
                self._speaker_verifier.enroll(raw_pcm, sample_rate=self._config.sample_rate)
            self._last_meta["media_peak"] = round(live_media, 3)
            self._last_meta["speaker_sim"] = 1.0
            return True

        if (
            self._config.speaker_verify_mode == "when_media_playing"
            and not media_playing
            and not force_verify
        ):
            self._last_meta["media_peak"] = round(live_media, 3)
            # Still build multi-sample quiet voiceprint cleanly without ever rejecting owner speech.
            if (
                self._speaker_verifier.sample_count < 8
                and stt_conf >= 0.55
                and raw_pcm.size >= int(self._config.sample_rate * 0.65)
                and float(np.max(np.abs(raw_pcm))) >= 0.015
            ):
                adapt_thresh = 0.35 if self._speaker_verifier.sample_count < 3 else 0.48
                matched, sim = self._speaker_verifier.verify(
                    raw_pcm,
                    sample_rate=self._config.sample_rate,
                    min_similarity=adapt_thresh,
                )
                self._last_meta["speaker_sim"] = round(sim, 3)
                if matched:
                    self._speaker_verifier.enroll(raw_pcm, sample_rate=self._config.sample_rate)
            return True

        base_t = self._config.speaker_verify_threshold
        raw_low = f"{text} {self._last_meta.get('raw_text', '')}".lower()
        has_wake_cue = "fifi" in raw_low
        if media_playing:
            thresh = max(0.32, base_t - 0.08) if (live_media >= 0.15 and has_wake_cue) else base_t
        else:
            thresh = max(0.36, base_t - 0.07)
        target_pcm = raw_pcm
        win_len = int(self._config.sample_rate * 1.6)
        step = max(1, int(self._config.sample_rate * 0.25))
        if media_playing and raw_pcm.size >= int(self._config.sample_rate * 2.6):
            # Focus speaker verification on the loudest 1.6s segment so leading media bleed
            # doesn't dilute owner speech inside longer noisy utterances.
            best_start = 0
            best_rms = -1.0
            min_rms = 1e9
            for start in range(0, max(1, raw_pcm.size - win_len + 1), step):
                seg = raw_pcm[start : start + win_len]
                seg_rms = float(np.sqrt(np.mean(seg * seg)))
                if seg_rms > best_rms:
                    best_rms = seg_rms
                    best_start = start
                if seg_rms < min_rms:
                    min_rms = seg_rms
            if best_rms > max(1e-5, min_rms * 1.45):
                target_pcm = raw_pcm[best_start : best_start + win_len]
        verify_pcm = (
            self._noise_tracker.suppress_stationary_noise(target_pcm)
            if self._noise_tracker.is_noisy() or media_playing
            else target_pcm
        )
        matched, sim = self._speaker_verifier.verify(
            verify_pcm, sample_rate=self._config.sample_rate, min_similarity=thresh
        )
        self._last_meta["media_peak"] = round(live_media, 3)
        self._last_meta["speaker_sim"] = round(sim, 3)
        if not matched:
            if self._recorder is not None and raw_pcm.size > 0:
                self._recorder.record_audio_clip(
                    "rejected",
                    raw_pcm,
                    sample_rate=self._config.sample_rate,
                    meta={
                        "text": text,
                        "speaker_sim": round(sim, 3),
                        "media_peak": round(live_media, 3),
                        "mode": self._activation_mode,
                        **self._last_meta,
                    },
                )
            if self._on_speaker_rejected is not None:
                self._on_speaker_rejected(text, sim, live_media)
            return False
        adapt_thresh = 0.35 if self._speaker_verifier.sample_count < 3 else 0.50
        if (
            not media_playing
            and sim >= adapt_thresh
            and self._speaker_verifier.sample_count < 8
            and raw_pcm.size >= int(self._config.sample_rate * 0.65)
        ):
            self._speaker_verifier.enroll(raw_pcm, sample_rate=self._config.sample_rate)
        return True

    def _clean_transcript_text(
        self, raw_text: str, *, allow_rewake: bool
    ) -> tuple[Literal["ok", "re_wake", "empty"], str]:
        cleaned = raw_text.strip()
        if not cleaned:
            return "empty", ""

        if self._activation_mode == "wake_word":
            matched, remainder = match_wake_phrase(cleaned, self._config.wake_phrases)
            if matched:
                cleaned = remainder
                if not cleaned:
                    return ("re_wake", "") if allow_rewake else ("empty", "")
            stripped = strip_wake_wrappers(cleaned, self._config.wake_phrases)
            return ("ok", stripped or cleaned)

        stripped = strip_wake_wrappers(cleaned, self._config.wake_phrases)
        if not stripped:
            # In Always On mode, standalone "Hey Fifi" stays conversational instead of dropping.
            return "ok", cleaned
        return "ok", stripped

    def _transcribe_command(
        self, frames: list[NDArray[np.int16]]
    ) -> tuple[Literal["ok", "re_wake", "empty"], str, float, str]:
        if not frames:
            return "empty", "", 0.0, "en"
        raw_pcm = np.concatenate(frames).astype(np.float32) / 32768.0
        if self._vad_gate is not None:
            vad_pcm = (
                self._noise_tracker.suppress_stationary_noise(raw_pcm)
                if self._noise_tracker.is_noisy()
                else raw_pcm
            )
            try:
                if not self._vad_gate.is_speech(vad_pcm, sample_rate=self._config.sample_rate):
                    return "empty", "", 0.0, "en"
            except Exception:
                pass
        clean_pcm = (
            highpass_rumble(raw_pcm, sample_rate=self._config.sample_rate)
            if self._noise_tracker.is_noisy()
            else raw_pcm
        )
        pcm = normalize_speech_gain(clean_pcm)
        try:
            with self._stt_lock:
                result = self._stt.transcribe(pcm, sample_rate=self._config.sample_rate)
        except Exception as exc:
            self._bus.publish(ErrorEvent(source="stt", message=str(exc)))
            return "empty", "", 0.0, "en"

        status, cleaned = self._clean_transcript_text(result.text, allow_rewake=True)
        self._last_meta = {
            "raw_text": result.text.strip(),
            "stt_confidence": round(result.confidence, 3),
            "stt_ms": round(result.latency_ms, 1),
        }
        return status, cleaned, result.latency_ms, result.language

    def _emit_interim_async(
        self, frames_snapshot: list[NDArray[np.int16]], generation: int
    ) -> None:
        """Run non-blocking interim Whisper preview off the audio loop thread."""
        if not frames_snapshot or not self._interim_busy.acquire(blocking=False):
            return

        def _worker() -> None:
            try:
                if self._stop_event.is_set() or generation != self._capture_generation:
                    return
                pcm = normalize_speech_gain(
                    np.concatenate(frames_snapshot).astype(np.float32) / 32768.0
                )
                with self._stt_lock:
                    result = self._stt.transcribe(pcm, sample_rate=self._config.sample_rate)
                if self._stop_event.is_set() or generation != self._capture_generation:
                    return
                status, cleaned = self._clean_transcript_text(result.text, allow_rewake=False)
                if status != "ok":
                    return
                if generation == self._capture_generation:
                    self._bus.publish(
                        TranscriptEvent(
                            text=cleaned,
                            is_final=False,
                            latency_ms=result.latency_ms,
                            language=result.language,
                        )
                    )
            except Exception:
                pass
            finally:
                self._interim_busy.release()

        threading.Thread(target=_worker, name="fifi-interim-stt", daemon=True).start()

    def _emit_transcription(self, frames: list[NDArray[np.int16]], is_final: bool) -> bool:
        if not frames:
            return False
        pcm = normalize_speech_gain(np.concatenate(frames).astype(np.float32) / 32768.0)
        try:
            with self._stt_lock:
                result = self._stt.transcribe(pcm, sample_rate=self._config.sample_rate)
        except Exception as exc:
            self._bus.publish(ErrorEvent(source="stt", message=str(exc)))
            return False

        status, cleaned = self._clean_transcript_text(result.text, allow_rewake=False)
        if status != "ok":
            return False

        self._bus.publish(
            TranscriptEvent(
                text=cleaned,
                is_final=is_final,
                latency_ms=result.latency_ms,
                language=result.language,
            )
        )
        return True
