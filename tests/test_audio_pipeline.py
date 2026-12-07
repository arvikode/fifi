"""Tests for VoicePipeline wake-word, 'Hey Fifi' phrase gate, interim, and final STT."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from fifi.audio.noise import FirstOrderHighPass, NoiseProfileTracker, highpass_rumble
from fifi.audio.pipeline import VoicePipeline, normalize_speech_gain
from fifi.audio.speaker import SpeakerVerifier, extract_kaldi_fbank
from fifi.config import AudioConfig
from fifi.core.recorder import SessionRecorder, load_latest_session_events
from fifi.events import (
    AgentState,
    BargeInEvent,
    EventBus,
    StateChangedEvent,
    TranscriptEvent,
    WakeDetectedEvent,
)
from fifi.providers.base import STTResult
from fifi.providers.wake_phrase import match_wake_phrase


class FakeClock:
    def __init__(self, step_sec: float = 0.08) -> None:
        self.now = 0.0
        self._step = step_sec

    def __call__(self) -> float:
        return self.now

    def advance(self) -> None:
        self.now += self._step


class FakeWakeWord:
    def __init__(self, trigger_indices: set[int]) -> None:
        self._trigger_indices = trigger_indices
        self.calls = 0
        self.reset_count = 0

    @property
    def wake_word(self) -> str:
        return "hey_jarvis"

    def predict(self, audio_int16: NDArray[np.int16]) -> float:
        del audio_int16
        idx = self.calls
        self.calls += 1
        return 0.92 if idx in self._trigger_indices else 0.05

    def reset(self) -> None:
        self.reset_count += 1


class FakeSTT:
    def __init__(self, responses: list[str] | None = None) -> None:
        self.calls = 0
        self._responses = responses or ["open my browser"]

    def transcribe(
        self,
        audio: NDArray[np.float32],
        sample_rate: int = 16000,
    ) -> STTResult:
        del audio, sample_rate
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return STTResult(text=self._responses[idx], language="en", latency_ms=42.0)


class FakeVADGate:
    def __init__(self, speech_allowed: bool = True) -> None:
        self.calls = 0
        self._speech_allowed = speech_allowed

    def is_speech(self, audio: NDArray[np.float32], sample_rate: int = 16000) -> bool:
        del audio, sample_rate
        self.calls += 1
        return self._speech_allowed


def _silence_frame(samples: int = 1280) -> NDArray[np.int16]:
    return np.zeros(samples, dtype=np.int16)


def _speech_frame(samples: int = 1280, amp: int = 3500) -> NDArray[np.int16]:
    t = np.arange(samples, dtype=np.float32)
    return (np.sin(t * 0.25) * amp).astype(np.int16)


def test_match_wake_phrase_variants() -> None:
    assert match_wake_phrase("Hey Fifi") == (True, "")
    assert match_wake_phrase("Hey Fifi, Fifi!") == (True, "")
    assert match_wake_phrase("Fifi!") == (True, "")
    assert match_wake_phrase("Hey, Fifi, open Chrome") == (True, "open Chrome")
    assert match_wake_phrase("Hey fee fee scroll down") == (True, "scroll down")
    assert match_wake_phrase("Hey Phoebe, open notepad") == (True, "open notepad")
    assert match_wake_phrase("Ok Fifi please check downloads") == (True, "please check downloads")
    assert match_wake_phrase("Can you check the weather") == (False, "")
    assert match_wake_phrase("Tell Phoebe hello") == (False, "")


def test_phrase_vad_wakes_on_hey_fifi_with_inline_command_and_ignores_chatter() -> None:
    clock = FakeClock(0.08)
    frames = (
        [_silence_frame() for _ in range(3)]
        + [_speech_frame() for _ in range(6)]
        + [_silence_frame() for _ in range(12)]
        + [_speech_frame() for _ in range(8)]
        + [_silence_frame() for _ in range(12)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    wakes: list[WakeDetectedEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    bus.subscribe(WakeDetectedEvent, wakes.append)

    stt = FakeSTT(["what time is it", "Hey Fifi, open my browser"])
    vad = FakeVADGate(speech_allowed=True)
    cfg = AudioConfig(
        wake_engine="phrase_vad",
        activation_mode="wake_word",
        silence_timeout_sec=0.75,
        interim_interval_sec=5.0,
        followup_window_sec=10.0,
    )

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        vad_gate=vad,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.run_loop()

    assert vad.calls == 2
    assert len(wakes) == 1
    assert wakes[0].trigger == "hey_fifi"
    assert len(transcripts) == 1
    assert transcripts[0].text == "open my browser"
    assert transcripts[0].is_final is True


def test_phrase_vad_skips_stt_when_vad_rejects_non_speech_noise() -> None:
    clock = FakeClock(0.08)
    frames = [_speech_frame() for _ in range(5)] + [_silence_frame() for _ in range(12)]
    frame_iter = iter(frames)

    bus = EventBus()
    stt = FakeSTT(["Hey Fifi"])
    vad = FakeVADGate(speech_allowed=False)
    cfg = AudioConfig(wake_engine="phrase_vad", activation_mode="wake_word")

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        vad_gate=vad,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.run_loop()

    assert vad.calls == 1
    assert stt.calls == 0


def test_standalone_hey_fifi_rearms_listening_without_emitting_fifi_as_command() -> None:
    clock = FakeClock(0.08)
    # Burst 1: "Hey Fifi" -> enters active LISTENING
    # Burst 2: "Hey Fifi" repeated -> re-arms LISTENING cleanly
    # Burst 3: "Hey Fifi, open notepad" -> emits "open notepad"
    frames = (
        [_speech_frame() for _ in range(4)]
        + [_silence_frame() for _ in range(10)]
        + [_speech_frame() for _ in range(4)]
        + [_silence_frame() for _ in range(12)]
        + [_speech_frame() for _ in range(5)]
        + [_silence_frame() for _ in range(12)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    wakes: list[WakeDetectedEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    bus.subscribe(WakeDetectedEvent, wakes.append)

    stt = FakeSTT(["Hey Fifi", "Fifi", "Hey Fifi, open notepad"])
    vad = FakeVADGate(speech_allowed=True)
    cfg = AudioConfig(
        wake_engine="phrase_vad",
        activation_mode="wake_word",
        silence_timeout_sec=0.75,
        interim_interval_sec=5.0,
        followup_window_sec=10.0,
    )

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        vad_gate=vad,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.run_loop()

    final_transcripts = [t for t in transcripts if t.is_final]
    assert len(wakes) == 2
    assert len(final_transcripts) == 1
    assert final_transcripts[0].text == "open notepad"


def test_openwakeword_gates_stt_until_triggered_and_emits_interim_and_final() -> None:
    clock = FakeClock(0.08)
    # 5 idle silence frames, trigger on frame #5, 14 speech frames, 16 silence frames
    frames = (
        [_silence_frame() for _ in range(5)]
        + [_silence_frame()]
        + [_speech_frame() for _ in range(14)]
        + [_silence_frame() for _ in range(16)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    states: list[AgentState] = []
    transcripts: list[TranscriptEvent] = []
    wakes: list[WakeDetectedEvent] = []
    bus.subscribe(StateChangedEvent, lambda e: states.append(e.state))
    bus.subscribe(TranscriptEvent, transcripts.append)
    bus.subscribe(WakeDetectedEvent, wakes.append)

    stt = FakeSTT(["open my browser"])
    wake = FakeWakeWord(trigger_indices={5})
    cfg = AudioConfig(
        chunk_samples=1280,
        wake_engine="openwakeword",
        activation_mode="wake_word",
        silence_timeout_sec=0.8,
        interim_interval_sec=0.5,
        followup_window_sec=0.0,
    )

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=wake,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.run_loop()

    assert wake.reset_count == 1
    assert len(wakes) == 1
    assert wakes[0].trigger == "hey_jarvis"
    assert any(not t.is_final for t in transcripts)
    assert any(t.is_final and t.text == "open my browser" for t in transcripts)
    assert AgentState.LISTENING in states
    assert AgentState.TRANSCRIBING in states
    assert states[-1] == AgentState.IDLE


def test_mute_blocks_wake_and_continuous_triggers() -> None:
    clock = FakeClock(0.08)
    frames = [_speech_frame() for _ in range(10)]
    frame_iter = iter(frames)

    bus = EventBus()
    stt = FakeSTT()
    cfg = AudioConfig(activation_mode="continuous")

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.set_muted(True)
    pipeline.run_loop()

    assert stt.calls == 0


def _run_speaking_probe(cfg: AudioConfig, amp: int) -> int:
    clock = FakeClock(0.08)
    frames = [_speech_frame(amp=amp) for _ in range(10)]
    frame_iter = iter(frames)

    bus = EventBus()
    stt = FakeSTT(["Hey Fifi"])

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.set_speaking(True)
    pipeline.run_loop()
    return stt.calls


def test_speaking_flag_prevents_tts_self_trigger_echo() -> None:
    assert (
        _run_speaking_probe(AudioConfig(activation_mode="continuous", barge_in_enabled=False), 3500)
        == 0
    )
    assert (
        _run_speaking_probe(AudioConfig(activation_mode="continuous", barge_in_enabled=True), 600)
        == 0
    )


def test_barge_in_interrupts_speaking_and_captures_interjection() -> None:
    clock = FakeClock(0.08)
    frames = [_speech_frame(amp=3500) for _ in range(8)] + [_silence_frame() for _ in range(18)]
    frame_iter = iter(frames)

    bus = EventBus()
    barges: list[BargeInEvent] = []
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(BargeInEvent, barges.append)
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["wait stop talking"])
    vad = FakeVADGate(speech_allowed=True)
    cfg = AudioConfig(activation_mode="wake_word", barge_in_enabled=True)

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        vad_gate=vad,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.set_speaking(True)
    pipeline.run_loop()

    assert len(barges) == 1
    assert any(t.is_final and t.text == "wait stop talking" for t in transcripts)


def test_quiet_speech_and_gain_normalization() -> None:
    quiet_pcm = (np.ones(1600, dtype=np.float32) * 0.02)
    boosted = normalize_speech_gain(quiet_pcm)
    assert float(np.max(np.abs(boosted))) > 0.10

    silent_pcm = np.zeros(1600, dtype=np.float32)
    assert float(np.max(np.abs(normalize_speech_gain(silent_pcm)))) == 0.0

    # Simulate quiet speaker (amp=320 => rms ~ 0.0069, below old 0.012 cutoff)
    clock = FakeClock(0.08)
    frames = (
        [_speech_frame(amp=320) for _ in range(5)]
        + [_silence_frame() for _ in range(18)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["Hey Fifi, check the time"])
    vad = FakeVADGate(speech_allowed=True)
    cfg = AudioConfig(wake_engine="phrase_vad", activation_mode="wake_word")

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        vad_gate=vad,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.run_loop()

    assert any(t.is_final and t.text == "check the time" for t in transcripts)


class _StubSpeakerVerifier(SpeakerVerifier):
    def __init__(self, *, sim_scores: list[float], enrolled: bool = False) -> None:
        self._scores = list(sim_scores)
        self._enrolled = enrolled
        self.enrolls = 0
        self.verifies = 0

    @property
    def is_enrolled(self) -> bool:
        return self._enrolled

    @property
    def sample_count(self) -> int:
        return 1 if self._enrolled else 0

    def enroll(self, pcm_f32: NDArray[np.float32], sample_rate: int = 16000) -> bool:
        del pcm_f32, sample_rate
        self.enrolls += 1
        self._enrolled = True
        return True

    def verify(
        self,
        pcm_f32: NDArray[np.float32],
        *,
        sample_rate: int = 16000,
        min_similarity: float = 0.45,
    ) -> tuple[bool, float]:
        del pcm_f32, sample_rate
        score = self._scores[min(self.verifies, len(self._scores) - 1)]
        self.verifies += 1
        return score >= min_similarity, score


def test_kaldi_fbank_and_music_speaker_rejection(tmp_path: Path) -> None:
    tone = (np.sin(np.arange(16000, dtype=np.float32) * 0.15) * 0.25).astype(np.float32)
    fbank = extract_kaldi_fbank(tone, sample_rate=16000)
    assert fbank.ndim == 3 and fbank.shape[0] == 1 and fbank.shape[2] == 80
    assert np.isfinite(fbank).all()

    # 1) First quiet utterance auto-enrolls user voice; 2) During music, alien voice rejects;
    # 3) Enrolled user talking over music gets accepted cleanly!
    clock = FakeClock(0.08)
    quiet_frames = (
        [_speech_frame(amp=2600) for _ in range(10)]
        + [_silence_frame() for _ in range(18)]
        + [_speech_frame(amp=3200) for _ in range(10)]
        + [_silence_frame() for _ in range(18)]
        + [_speech_frame(amp=3200) for _ in range(10)]
        + [_silence_frame() for _ in range(18)]
    )
    frame_iter = iter(quiet_frames)
    media_state = [0.0]
    call_idx = [0]

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    rejected: list[tuple[str, float, float]] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["open youtube", "singing lyrics yeah", "scroll down"])
    verifier = _StubSpeakerVerifier(sim_scores=[0.20, 0.78], enrolled=False)
    cfg = AudioConfig(
        activation_mode="continuous",
        speaker_verify_enabled=True,
        speaker_verify_threshold=0.45,
        speaker_verify_mode="always",
        interim_interval_sec=0.0,
        followup_window_sec=0.0,
    )

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            call_idx[0] += 1
            media_state[0] = 0.0 if call_idx[0] < 28 else 0.22
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    rec = SessionRecorder(root_dir=tmp_path / "recordings")
    rec.start_session()
    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        clock=clock,
        speaker_verifier=verifier,  # type: ignore[arg-type]
        media_peak_fn=lambda: media_state[0],
        on_speaker_rejected=lambda txt, sim, mp: rejected.append((txt, sim, mp)),
        recorder=rec,
    )
    pipeline.run_loop()

    finals = [t.text for t in transcripts if t.is_final]
    assert verifier.enrolls >= 1
    assert "open youtube" in finals
    assert "scroll down" in finals
    assert "singing lyrics yeah" not in finals
    assert len(rejected) == 1
    assert rejected[0][0] == "singing lyrics yeah"
    _, events = load_latest_session_events(tmp_path / "recordings")
    clips = [e for e in events if e.get("kind") == "audio_clip"]
    assert any(c.get("category") == "accepted" and Path(str(c["wav"])).exists() for c in clips)
    assert any(c.get("category") == "rejected" and Path(str(c["wav"])).exists() for c in clips)


def test_speaker_v1_single_sample_resets_and_when_media_playing_enrolls(tmp_path: Path) -> None:
    from fifi.audio.speaker import SpeakerVerifier

    vp = tmp_path / "voiceprint.npz"
    np.savez_compressed(
        vp,
        centroid=np.ones(192, dtype=np.float32) / np.sqrt(192.0),
        sample_count=np.array(1, dtype=np.int32),
    )
    loaded = SpeakerVerifier(model_dir=tmp_path, voiceprint_path=vp)
    assert loaded.is_enrolled is False

    # Format v3 multi-sample centroid reloads normally (v1/v2 reset safely).
    vp2 = tmp_path / "voiceprint_v2.npz"
    np.savez_compressed(
        vp2,
        centroid=np.ones(192, dtype=np.float32) / np.sqrt(192.0),
        sample_count=np.array(3, dtype=np.int32),
        format_version=np.array(3, dtype=np.int32),
    )
    loaded_v2 = SpeakerVerifier(model_dir=tmp_path, voiceprint_path=vp2)
    assert loaded_v2.is_enrolled is True
    assert loaded_v2.sample_count == 3

    # Low-confidence background speech (e.g. non-English TV babble) must NEVER auto-enroll.
    low_stt = FakeSTT(["random background talk"])
    low_verifier = _StubSpeakerVerifier(sim_scores=[0.9], enrolled=False)
    low_frames = (
        [_speech_frame(amp=2600) for _ in range(10)]
        + [_silence_frame() for _ in range(18)]
    )
    low_iter = iter(low_frames)
    low_clock = FakeClock(0.08)
    low_pipe: VoicePipeline

    def next_low_frame() -> NDArray[np.int16] | None:
        try:
            f = next(low_iter)
            low_clock.advance()
            return f
        except StopIteration:
            low_pipe._stop_event.set()
            return None

    low_pipe = VoicePipeline(
        config=AudioConfig(
            activation_mode="continuous",
            speaker_verify_enabled=True,
            speaker_verify_mode="when_media_playing",
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=EventBus(),
        stt=low_stt,
        wake_word=None,
        frame_source=next_low_frame,
        clock=low_clock,
        speaker_verifier=low_verifier,  # type: ignore[arg-type]
        media_peak_fn=lambda: 0.0,
    )
    # Inject low stt_confidence metadata to simulate non-English background TV speech.
    orig_transcribe = low_pipe._transcribe_command

    def fake_low_transcribe(
        frames_arg: list[NDArray[np.int16]],
    ) -> tuple[Literal["ok", "re_wake", "empty"], str, float, str]:
        out = orig_transcribe(frames_arg)
        low_pipe._last_meta["stt_confidence"] = 0.33
        return out

    low_pipe._transcribe_command = fake_low_transcribe  # type: ignore[method-assign]
    low_pipe.run_loop()
    assert low_verifier.enrolls == 0

    # Quiet speech under when_media_playing mode never rejects AND adds sample 2 to centroid.
    clock = FakeClock(0.08)
    frames = [_speech_frame(amp=2600) for _ in range(10)] + [_silence_frame() for _ in range(18)]
    frame_iter = iter(frames)
    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    verifier = _StubSpeakerVerifier(sim_scores=[0.42], enrolled=True)
    cfg = AudioConfig(
        activation_mode="continuous",
        speaker_verify_enabled=True,
        speaker_verify_threshold=0.40,
        speaker_verify_mode="when_media_playing",
        interim_interval_sec=0.0,
        followup_window_sec=0.0,
    )
    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=FakeSTT(["open calculator"]),
        wake_word=None,
        frame_source=next_frame,
        clock=clock,
        speaker_verifier=verifier,  # type: ignore[arg-type]
        media_peak_fn=lambda: 0.0,
    )
    pipeline.run_loop()
    assert verifier.enrolls == 1
    assert any(t.is_final and t.text == "open calculator" for t in transcripts)


def test_soft_trailing_speech_rescued_by_vad_and_slow_stt_skips_pause_stall() -> None:
    clock = FakeClock(0.08)
    loud = _speech_frame(amp=1200)
    # Borderline soft trailing speech (~0.0020 RMS) below 0.0032 RMS threshold
    soft = _speech_frame(amp=95)
    silence = _silence_frame()

    # 4 loud frames -> 18 soft frames rescued by VAD (1.44s > 1.25s base pause!) -> 18 silence
    frames = (
        [loud for _ in range(4)]
        + [soft for _ in range(18)]
        + [silence for _ in range(18)]
    )
    frame_iter = iter(frames)

    class _NoInterimSTT(FakeSTT):
        supports_streaming_interim = False

    class _SelectiveVADGate:
        def __init__(self) -> None:
            self.calls = 0

        def is_speech(self, audio: NDArray[np.float32], sample_rate: int = 16000) -> bool:
            del sample_rate
            self.calls += 1
            return float(np.sqrt(np.mean(audio**2))) >= 0.0012

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = _NoInterimSTT(["open youtube actually"])
    vad = _SelectiveVADGate()
    pipe: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipe._stop_event.set()
            return None

    pipe = VoicePipeline(
        config=AudioConfig(
            activation_mode="continuous",
            speech_rms_threshold=0.0032,
            silence_timeout_sec=1.0,
            extended_silence_timeout_sec=2.4,
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        vad_gate=vad,
        clock=clock,
    )
    pipe.run_loop()

    # Soft voice did NOT split into two utterances AND slow STT only called once cleanly.
    finals = [t for t in transcripts if t.is_final]
    assert len(finals) == 1
    assert stt.calls == 1
    assert vad.calls >= 1


def test_continuous_idle_rejects_room_hum_via_vad_without_blocking_startup() -> None:
    clock = FakeClock(0.08)
    room_hum = _speech_frame(amp=220)  # ~0.0047 RMS (> 0.0032 threshold), non-speech room hum
    frames = [room_hum for _ in range(12)] + [_silence_frame() for _ in range(4)]
    frame_iter = iter(frames)

    bus = EventBus()
    wakes: list[WakeDetectedEvent] = []
    bus.subscribe(WakeDetectedEvent, wakes.append)
    stt = FakeSTT(["should never run"])
    vad = FakeVADGate(speech_allowed=False)
    pipe: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipe._stop_event.set()
            return None

    pipe = VoicePipeline(
        config=AudioConfig(
            activation_mode="continuous",
            speech_rms_threshold=0.0032,
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        vad_gate=vad,
        clock=clock,
    )
    pipe.run_loop()

    assert wakes == []
    assert stt.calls == 0
    assert vad.calls >= 1


def test_continuous_idle_wakes_on_quiet_speech_around_00023_rms() -> None:
    clock = FakeClock(0.08)
    quiet_speech = _speech_frame(amp=108)  # ~0.00233 RMS matching real quiet laptop mic clips
    frames = (
        [_silence_frame() for _ in range(3)]
        + [quiet_speech for _ in range(10)]
        + [_silence_frame() for _ in range(18)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    wakes: list[WakeDetectedEvent] = []
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(WakeDetectedEvent, wakes.append)
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["open calculator"])
    vad = FakeVADGate(speech_allowed=True)
    pipe: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipe._stop_event.set()
            return None

    pipe = VoicePipeline(
        config=AudioConfig(
            activation_mode="continuous",
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        vad_gate=vad,
        clock=clock,
    )
    pipe.run_loop()

    assert len(wakes) == 1
    assert [t.text for t in transcripts] == ["open calculator"]


def test_command_capture_rescues_soft_leading_frames_via_vad_before_speech_seen() -> None:
    clock = FakeClock(0.08)
    soft_speech = _speech_frame(amp=72)  # ~0.00155 RMS (< 0.0021 threshold) rescued via VAD
    frames = (
        [_silence_frame(), _silence_frame()]
        + [soft_speech for _ in range(6)]
        + [_silence_frame() for _ in range(18)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["open my browser"])
    vad = FakeVADGate(speech_allowed=True)
    wake = FakeWakeWord(trigger_indices={1})
    pipe: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipe._stop_event.set()
            return None

    pipe = VoicePipeline(
        config=AudioConfig(
            wake_engine="openwakeword",
            activation_mode="wake_word",
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=bus,
        stt=stt,
        wake_word=wake,
        frame_source=next_frame,
        vad_gate=vad,
        clock=clock,
    )
    pipe.run_loop()

    assert stt.calls == 1
    assert [t.text for t in transcripts] == ["open my browser"]


def test_noise_tracker_filters_rumble_and_adapts_above_old_cap() -> None:
    t = np.arange(16000, dtype=np.float32) / 16000.0
    rumble = (np.sin(2.0 * np.pi * 60.0 * t) * 0.025).astype(np.float32)
    voice_band = (np.sin(2.0 * np.pi * 600.0 * t) * 0.025).astype(np.float32)
    hp_rumble = highpass_rumble(rumble, sample_rate=16000)
    hp_voice = highpass_rumble(voice_band, sample_rate=16000)
    assert float(np.sqrt(np.mean(hp_rumble**2))) < float(np.sqrt(np.mean(rumble**2))) * 0.30
    assert float(np.sqrt(np.mean(hp_voice**2))) > float(np.sqrt(np.mean(voice_band**2))) * 0.85

    hp_stream = FirstOrderHighPass(sample_rate=16000)
    tracker = NoiseProfileTracker(sample_rate=16000, initial_ambient_rms=0.001)
    noisy_chunk = ((np.sin(2.0 * np.pi * 600.0 * t[:640]) * 0.025) * 32768.0).astype(np.int16)
    for _ in range(30):
        hp_f = hp_stream.process_int16(noisy_chunk)
        tracker.update(hp_f, float(np.sqrt(np.mean(hp_f * hp_f))))
    assert tracker.ambient_rms > 0.012
    assert tracker.is_noisy() is True
    denoised = tracker.suppress_stationary_noise(rumble + voice_band)
    assert denoised.shape == voice_band.shape
    assert np.isfinite(denoised).all()


def test_quiet_user_voice_around_0010_rms_triggers_barge_in_immediately() -> None:
    clock = FakeClock(0.08)
    quiet_tts = _speech_frame(amp=120)  # ~0.0026 RMS gentle TTS speaker bleed
    user_interrupt = _speech_frame(amp=460)  # ~0.0099 RMS normal laptop mic voice (< old 0.030)
    frames = (
        [quiet_tts for _ in range(5)]
        + [user_interrupt for _ in range(5)]
        + [_silence_frame() for _ in range(18)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    barges: list[BargeInEvent] = []
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(BargeInEvent, barges.append)
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["stop talking"])
    vad = FakeVADGate(speech_allowed=True)
    pipe: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipe._stop_event.set()
            return None

    pipe = VoicePipeline(
        config=AudioConfig(
            activation_mode="continuous",
            barge_in_enabled=True,
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        vad_gate=vad,
        clock=clock,
    )
    pipe.set_speaking(True)
    pipe.run_loop()

    assert len(barges) == 1
    assert any(t.is_final and t.text == "stop talking" for t in transcripts)


def test_noisy_room_adapts_floor_and_endpoints_without_18s_hang() -> None:
    clock = FakeClock(0.08)
    fan_hum = _speech_frame(amp=250)  # ~0.0054 RMS room noise (> 0.0021 threshold)
    user_voice = _speech_frame(amp=800)  # ~0.0173 RMS user command above room noise
    frames = (
        [fan_hum for _ in range(12)]
        + [user_voice for _ in range(6)]
        + [fan_hum for _ in range(18)]
    )
    frame_iter = iter(frames)

    class _SNRSelectiveVAD:
        def is_speech(self, audio: NDArray[np.float32], sample_rate: int = 16000) -> bool:
            del sample_rate
            if audio.size < 512:
                return float(np.sqrt(np.mean(audio * audio))) > 0.008
            peak_win = max(
                float(np.sqrt(np.mean(audio[i : i + 512] ** 2)))
                for i in range(0, audio.size - 511, 256)
            )
            return peak_win > 0.008

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["open browser"])
    pipe: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipe._stop_event.set()
            return None

    pipe = VoicePipeline(
        config=AudioConfig(
            activation_mode="continuous",
            silence_timeout_sec=1.0,
            extended_silence_timeout_sec=1.5,
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        vad_gate=_SNRSelectiveVAD(),  # type: ignore[arg-type]
        clock=clock,
    )
    pipe.run_loop()

    assert pipe.ambient_rms > 0.0025
    assert [t.text for t in transcripts] == ["open browser"]


def test_youtube_shorts_bleed_learns_floor_and_isolates_wake_peak() -> None:
    clock = FakeClock(0.08)
    shorts_bleed = _speech_frame(amp=180)  # ~0.0039 RMS continuous Shorts leak from speakers
    louder_bleed = _speech_frame(amp=320)  # ~0.0069 RMS spike before user starts speaking
    user_voice = _speech_frame(amp=2400)  # ~0.052 RMS live user command over Shorts
    frames = (
        # 1) Shorts leak triggers one clip -> rejected, raising learned media_bleed_rms floor.
        [shorts_bleed for _ in range(10)]
        + [_silence_frame() for _ in range(16)]
        # 2) Same continuous Shorts leak is now ignored cleanly without wasting Whisper calls.
        + [shorts_bleed for _ in range(14)]
        + [_silence_frame() for _ in range(16)]
        # 3) Long noisy utterance: leading spike bleed + owner command saying Fifi + trailing bleed
        + [louder_bleed for _ in range(20)]
        + [user_voice for _ in range(10)]
        + [louder_bleed for _ in range(16)]
        + [_silence_frame() for _ in range(18)]
    )
    frame_iter = iter(frames)

    class _RecordingVerifier(_StubSpeakerVerifier):
        def __init__(self, sim_scores: list[float]) -> None:
            super().__init__(sim_scores=sim_scores, enrolled=True)
            self.seen_lengths: list[int] = []
            self.seen_rms: list[float] = []

        def verify(
            self,
            pcm_f32: NDArray[np.float32],
            *,
            sample_rate: int = 16000,
            min_similarity: float = 0.45,
        ) -> tuple[bool, float]:
            self.seen_lengths.append(int(pcm_f32.size))
            self.seen_rms.append(float(np.sqrt(np.mean(pcm_f32 * pcm_f32))))
            return super().verify(pcm_f32, sample_rate=sample_rate, min_similarity=min_similarity)

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    rejected: list[float] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    stt = FakeSTT(["go to the distance", "Fifi pause this video"])
    verifier = _RecordingVerifier(sim_scores=[0.30, 0.38])
    vad = FakeVADGate(speech_allowed=True)
    pipe: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipe._stop_event.set()
            return None

    pipe = VoicePipeline(
        config=AudioConfig(
            activation_mode="continuous",
            speaker_verify_enabled=True,
            speaker_verify_threshold=0.45,
            speaker_verify_mode="when_media_playing",
            silence_timeout_sec=0.8,
            extended_silence_timeout_sec=1.2,
            interim_interval_sec=0.0,
            followup_window_sec=0.0,
        ),
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        vad_gate=vad,
        clock=clock,
        speaker_verifier=verifier,  # type: ignore[arg-type]
        media_peak_fn=lambda: 0.28,
        on_speaker_rejected=lambda _txt, sim, _th: rejected.append(sim),
    )
    pipe.run_loop()

    assert len(rejected) == 1
    assert stt.calls == 2
    assert verifier.verifies == 2
    # Long 2nd utterance (>2.6s) was narrowed to the high-energy 1.6s window around user voice.
    assert verifier.seen_lengths[-1] <= 26000
    assert verifier.seen_rms[-1] > 0.02
    assert any(t.is_final and "pause this video" in t.text.lower() for t in transcripts)
