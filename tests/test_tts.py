"""Tests for local natural TTS factory, playback shaping, and text sanitization."""

from __future__ import annotations

import threading

import numpy as np
from numpy.typing import NDArray

from fifi.config import TTSConfig
from fifi.providers.tts import build_tts_provider
from fifi.providers.tts_common import (
    CallbackAudioPlayer,
    WindowsSAPITTSProvider,
    clean_for_speech,
    shape_pcm_chunk,
    upsample_2x_cubic,
)
from fifi.providers.tts_kokoro import KokoroTTSProvider
from fifi.providers.tts_piper import PiperTTSProvider


def test_clean_for_speech_strips_markdown_artifacts() -> None:
    raw = "### Answer\nSee **this** `code` and [link](https://example.com)!\n```py\nx=1\n```"
    assert clean_for_speech(raw) == "Answer See this code and link!"


def test_build_tts_provider_routing_and_fallbacks() -> None:
    assert build_tts_provider(TTSConfig(enabled=False)) is None
    assert isinstance(build_tts_provider(TTSConfig(provider="sapi")), WindowsSAPITTSProvider)
    assert isinstance(build_tts_provider(TTSConfig(provider="piper")), PiperTTSProvider)
    assert isinstance(build_tts_provider(TTSConfig(provider="auto")), KokoroTTSProvider)
    # Explicit Piper hyphenated voice in auto mode still honors Piper smoothly.
    assert isinstance(
        build_tts_provider(TTSConfig(provider="auto", voice="en_US-lessac-high")),
        PiperTTSProvider,
    )


def test_shape_pcm_chunk_fades_edges_and_pads_tail() -> None:
    tone = np.full(1200, 0.25, dtype=np.float32)
    shaped = shape_pcm_chunk(tone, sample_rate=24000, fade_ms=3.0, tail_pad_ms=50.0, gain=1.2)
    assert shaped.size == 1200 + 1200
    assert shaped[0] == 0.0
    assert float(np.max(np.abs(shaped))) <= 0.94 + 1e-4
    assert np.all(shaped[-1200:] == 0.0)


def test_upsample_2x_cubic_doubles_rate_smoothly() -> None:
    src = np.sin(np.linspace(0.0, 6.28, 64, dtype=np.float32)).astype(np.float32)
    up = upsample_2x_cubic(src)
    assert up.size == 128
    assert float(np.max(np.abs(up))) <= 1.0


def test_callback_audio_player_streams_continuously_and_aborts_cleanly() -> None:
    stop = threading.Event()
    player = CallbackAudioPlayer(48000, stop, channels=2, blocksize=512)
    player.push(np.full(600, 0.25, dtype=np.float32))
    player.push(np.full(300, 0.5, dtype=np.float32))

    block1 = np.empty((512, 2), dtype=np.float32)
    assert player.render_block(block1, 512) is True
    assert np.allclose(block1, 0.25)

    # Second block drains remaining 88 of chunk1 + 300 of chunk2 + zero pad (zero underflow click).
    block2 = np.empty((512, 2), dtype=np.float32)
    assert player.render_block(block2, 512) is True
    assert np.allclose(block2[:88], 0.25)
    assert np.allclose(block2[88:388], 0.5)
    assert np.all(block2[388:] == 0.0)

    # Push non-zero audio then trigger barge-in stop_event: must ramp down smoothly & stop.
    player.push(np.full(1024, 0.4, dtype=np.float32))
    block3 = np.empty((256, 2), dtype=np.float32)
    assert player.render_block(block3, 256) is True
    stop.set()
    block4 = np.empty((256, 2), dtype=np.float32)
    assert player.render_block(block4, 256) is False
    assert float(block4[0, 0]) <= 0.41
    assert np.all(block4[-64:] == 0.0)


def test_kokoro_speak_stream_synced_fires_callback_on_audio_push(monkeypatch: object) -> None:
    events: list[str] = []

    class _FakeKokoroEngine:
        def get_voices(self) -> list[str]:
            return ["af_heart", "af_bella"]

        def get_voice_style(self, name: str) -> NDArray[np.float32]:
            del name
            return np.ones(4, dtype=np.float32)

        def create(
            self, text: str, voice: object, speed: float, lang: str
        ) -> tuple[NDArray[np.float32], int]:
            del text, voice, speed, lang
            return np.full(480, 0.2, dtype=np.float32), 24000

    class _FakePlayer:
        def __init__(self, sample_rate: int, stop_event: threading.Event) -> None:
            del stop_event
            self.sample_rate = sample_rate

        def start(self) -> None:
            events.append("player_start")

        def push(self, pcm_mono: NDArray[np.float32]) -> None:
            if float(np.max(np.abs(pcm_mono))) > 0.0:
                events.append("audio_push")

        def finish_and_close(self) -> None:
            events.append("player_close")

    provider = KokoroTTSProvider(TTSConfig(provider="auto", fillers_enabled=False))
    provider._kokoro = _FakeKokoroEngine()
    monkeypatch.setattr("fifi.providers.tts_kokoro.CallbackAudioPlayer", _FakePlayer)  # type: ignore[attr-defined]

    provider.speak_stream_synced(
        iter(["Opening YouTube.", "YouTube is open."]),
        on_chunk_start=lambda s: events.append(f"text:{s}"),
    )
    assert events == [
        "player_start",
        "audio_push",
        "text:Opening YouTube.",
        "audio_push",
        "text:YouTube is open.",
        "player_close",
    ]
