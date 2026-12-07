"""Streaming offline Piper VITS TTS provider (fast CPU fallback & high-speed option)."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import sounddevice as sd
from numpy.typing import NDArray

from fifi.config import TTSConfig
from fifi.providers.base import TTSProvider
from fifi.providers.tts_common import (
    DEFAULT_FILLERS,
    WindowsSAPITTSProvider,
    clean_for_speech,
    shape_pcm_chunk,
    write_interruptible,
)


def default_piper_cache_dir() -> Path:
    """Keep Piper voice ONNX files under LocalAppData on C:\\ by default."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "models" / "piper"


class PiperTTSProvider:
    """Streaming offline neural TTS via Piper ONNX with click-free output & RAM fillers."""

    def __init__(
        self,
        config: TTSConfig,
        fallback: TTSProvider | None = None,
    ) -> None:
        self._config = config
        self._fallback = fallback or WindowsSAPITTSProvider()
        self._lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._voice: object | None = None
        self._sample_rate: int = 22050
        self._filler_cache: list[tuple[int, NDArray[np.float32]]] = []
        self._filler_index = 0

    def _voice_name(self) -> str:
        voice = self._config.voice.strip()
        if "-" in voice:
            return voice
        return self._config.piper_voice

    def ensure_loaded(self) -> None:
        """Load the configured Piper ONNX voice model, downloading once if missing."""
        if self._voice is not None:
            return
        with self._lock:
            if self._voice is not None:
                return
            from piper_tts.download_voices import download_voice
            from piper_tts.voice import PiperVoice

            voice_name = self._voice_name()
            cache_dir = self._config.download_root or default_piper_cache_dir()
            cache_dir.mkdir(parents=True, exist_ok=True)
            onnx_path = cache_dir / f"{voice_name}.onnx"
            json_path = cache_dir / f"{voice_name}.onnx.json"
            if not (onnx_path.exists() and json_path.exists()):
                download_voice(voice_name, cache_dir)
            voice = PiperVoice.load(onnx_path, config_path=json_path, use_cuda=False)
            self._sample_rate = int(getattr(voice.config, "sample_rate", 22050))
            self._voice = voice

    def warmup_fillers(self) -> None:
        """Pre-synthesize short conversational fillers into RAM for 0 ms playback."""
        self.ensure_loaded()
        if self._filler_cache or self._voice is None:
            return
        from piper_tts.config import SynthesisConfig

        syn_cfg = SynthesisConfig(length_scale=self._config.length_scale)
        cached: list[tuple[int, NDArray[np.float32]]] = []
        for phrase in DEFAULT_FILLERS:
            chunks = list(self._voice.synthesize(phrase, syn_config=syn_cfg))  # type: ignore[attr-defined]
            if chunks:
                sr = int(chunks[0].sample_rate)
                raw_pcm = np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32)
                pcm = shape_pcm_chunk(raw_pcm, sr, fade_ms=4.0, tail_pad_ms=110.0)
                cached.append((sr, pcm))
        self._filler_cache = cached

    def play_filler(self) -> None:
        """Play a pre-synthesized thinking filler immediately from memory."""
        if not self._config.fillers_enabled:
            return
        self._stop_event.clear()
        if not self._filler_cache:
            try:
                self.warmup_fillers()
            except Exception:
                self._fallback.play_filler()
                return
        if not self._filler_cache or self._stop_event.is_set():
            return
        sr, audio = self._filler_cache[self._filler_index % len(self._filler_cache)]
        self._filler_index += 1
        with self._play_lock, sd.OutputStream(samplerate=sr, channels=1, dtype="float32") as stream:
            write_interruptible(stream, audio, self._stop_event)

    def speak(self, text: str) -> None:
        """Synthesize and stream-play `text` chunk-by-chunk."""
        spoken = clean_for_speech(text)
        if not spoken:
            return
        self.speak_stream(iter([spoken]))

    def speak_stream(self, sentences: Iterator[str]) -> None:
        """Stream synthesized audio continuously across incoming sentence chunks."""
        self._stop_event.clear()
        try:
            self.ensure_loaded()
        except Exception:
            self._fallback.speak_stream(sentences)
            return

        from piper_tts.config import SynthesisConfig

        syn_cfg = SynthesisConfig(length_scale=self._config.length_scale)
        assert self._voice is not None

        with (
            self._play_lock,
            sd.OutputStream(samplerate=self._sample_rate, channels=1, dtype="float32") as stream,
        ):
            for raw_sentence in sentences:
                if self._stop_event.is_set():
                    break
                spoken = clean_for_speech(raw_sentence)
                if not spoken:
                    continue
                chunks = list(self._voice.synthesize(spoken, syn_config=syn_cfg))  # type: ignore[attr-defined]
                if not chunks:
                    continue
                raw_pcm = np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32)
                pcm = shape_pcm_chunk(
                    raw_pcm,
                    self._sample_rate,
                    fade_ms=4.0,
                    tail_pad_ms=65.0,
                )
                if pcm.size > 0:
                    write_interruptible(stream, pcm, self._stop_event)

            if not self._stop_event.is_set():
                tail = np.zeros(int(self._sample_rate * 0.12), dtype=np.float32)
                write_interruptible(stream, tail, self._stop_event)

    def stop(self) -> None:
        """Interrupt active speech playback immediately."""
        self._stop_event.set()
        self._fallback.stop()
