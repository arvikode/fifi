"""Streaming local neural TTS via Kokoro-82M ONNX with 48 kHz WASAPI & fast barge-in."""

from __future__ import annotations

import contextlib
import os
import queue
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import onnxruntime as rt
from numpy.typing import NDArray

from fifi.config import TTSConfig
from fifi.providers.base import TTSProvider
from fifi.providers.tts_common import (
    DEFAULT_FILLERS,
    CallbackAudioPlayer,
    WindowsSAPITTSProvider,
    clean_for_speech,
    shape_pcm_chunk,
    upsample_2x_cubic,
)

_KOKORO_SAMPLE_RATE = 24000
_KOKORO_BASE_URL = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1"
)
_KOKORO_DEFAULT_VOICE = "af_heart+af_bella"


def default_kokoro_cache_dir() -> Path:
    """Keep Kokoro ONNX assets under LocalAppData on C:\\ by default."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "models" / "kokoro"


def _download_ipv4_asset(url: str, dest: Path) -> None:
    """Stream-download a release asset over IPv4 to avoid Windows IPv6 stall hangs."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    transport = httpx.HTTPTransport(local_address="0.0.0.0")
    try:
        with (
            httpx.Client(transport=transport, follow_redirects=True, timeout=180.0) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            with tmp.open("wb") as handle:
                for chunk in response.iter_bytes(chunk_size=1024 * 256):
                    handle.write(chunk)
        tmp.replace(dest)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


class KokoroTTSProvider:
    """High-naturalness local Kokoro-82M neural TTS with blended warmth & WASAPI playback."""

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
        self._kokoro: Any | None = None
        self._sample_rate = _KOKORO_SAMPLE_RATE
        self._filler_cache: list[tuple[int, NDArray[np.float32]]] = []
        self._filler_index = 0

    def _resolve_voice(self) -> str | NDArray[np.float32]:
        assert self._kokoro is not None
        raw = self._config.voice.strip()
        if not raw or "-" in raw:
            raw = _KOKORO_DEFAULT_VOICE
        if "+" in raw:
            parts = [p.strip() for p in raw.split("+") if p.strip()]
            available = set(self._kokoro.get_voices())
            valid = [p for p in parts if p in available]
            if len(valid) >= 2:
                v0 = np.asarray(self._kokoro.get_voice_style(valid[0]), dtype=np.float32)
                v1 = np.asarray(self._kokoro.get_voice_style(valid[1]), dtype=np.float32)
                blended: NDArray[np.float32] = np.asarray(
                    v0 * np.float32(0.55) + v1 * np.float32(0.45),
                    dtype=np.float32,
                )
                return blended
            if len(valid) == 1:
                return valid[0]
        return raw if raw in set(self._kokoro.get_voices()) else "af_heart"

    def _speech_speed(self) -> float:
        raw_speed = 1.0 / max(0.5, float(self._config.length_scale))
        return max(0.5, min(2.0, raw_speed))

    def ensure_loaded(self) -> None:
        """Load the Kokoro ONNX session onto physical CPU cores, downloading once if missing."""
        if self._kokoro is not None:
            return
        with self._lock:
            if self._kokoro is not None:
                return
            from kokoro_onnx import Kokoro

            cache_dir = self._config.download_root or default_kokoro_cache_dir()
            model_file = self._config.kokoro_model_file
            model_path = cache_dir / model_file
            voices_path = cache_dir / "voices-v1.0.bin"

            if not model_path.exists():
                _download_ipv4_asset(f"{_KOKORO_BASE_URL}/{model_file}", model_path)
            if not voices_path.exists():
                _download_ipv4_asset(f"{_KOKORO_BASE_URL}/voices-v1.0.bin", voices_path)

            opts = rt.SessionOptions()
            opts.intra_op_num_threads = 4
            opts.inter_op_num_threads = 1
            opts.execution_mode = rt.ExecutionMode.ORT_SEQUENTIAL
            session = rt.InferenceSession(
                str(model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            self._kokoro = Kokoro.from_session(session, str(voices_path))

    def warmup_fillers(self) -> None:
        """Warm Kokoro ONNX & phonemizer fast (<150 ms) without blocking startup on fillers."""
        self.ensure_loaded()
        if self._kokoro is not None:
            with contextlib.suppress(Exception):
                self._kokoro.create("Hi.", voice=self._resolve_voice(), speed=1.0, lang="en-us")

    def _populate_filler_cache(self) -> None:
        self.ensure_loaded()
        if self._filler_cache or self._kokoro is None:
            return
        voice = self._resolve_voice()
        speed = self._speech_speed()
        cached: list[tuple[int, NDArray[np.float32]]] = []
        for phrase in DEFAULT_FILLERS:
            samples, sr = self._kokoro.create(phrase, voice=voice, speed=speed, lang="en-us")
            pcm = shape_pcm_chunk(samples, int(sr), fade_ms=3.0, tail_pad_ms=90.0)
            if pcm.size > 0:
                cached.append((int(sr), pcm))
        self._filler_cache = cached

    def play_filler(self) -> None:
        """Play a pre-synthesized natural thinking filler immediately from memory."""
        if not self._config.fillers_enabled:
            return
        self._stop_event.clear()
        if not self._filler_cache:
            try:
                self._populate_filler_cache()
            except Exception:
                self._fallback.play_filler()
                return
        if not self._filler_cache or self._stop_event.is_set():
            return
        sr, audio = self._filler_cache[self._filler_index % len(self._filler_cache)]
        self._filler_index += 1
        target_sr = 48000 if sr * 2 == 48000 else sr
        player = CallbackAudioPlayer(target_sr, self._stop_event)
        with self._play_lock:
            player.start()
            try:
                out_audio = upsample_2x_cubic(audio) if player.sample_rate == sr * 2 else audio
                player.push(out_audio)
            finally:
                player.finish_and_close()

    def speak(self, text: str) -> None:
        """Synthesize and play `text` naturally using Kokoro-82M."""
        spoken = clean_for_speech(text)
        if not spoken:
            return
        self.speak_stream(iter([spoken]))

    def speak_stream(self, sentences: Iterator[str]) -> None:
        """Synthesize ahead and play via 48 kHz WASAPI with instant barge-in cancellation."""
        self.speak_stream_synced(sentences, on_chunk_start=None)

    def speak_stream_synced(
        self,
        sentences: Iterator[str],
        on_chunk_start: Callable[[str], None] | None = None,
    ) -> None:
        """Synthesize ahead, fire `on_chunk_start` at audio push time, & play over 48 kHz WASAPI."""
        self._stop_event.clear()
        try:
            self.ensure_loaded()
        except Exception:
            def _fallback_iter() -> Iterator[str]:
                for raw_sentence in sentences:
                    if self._stop_event.is_set():
                        break
                    if on_chunk_start is not None:
                        on_chunk_start(raw_sentence)
                    yield raw_sentence

            self._fallback.speak_stream(_fallback_iter())
            return

        assert self._kokoro is not None
        voice = self._resolve_voice()
        speed = self._speech_speed()
        pcm_queue: queue.Queue[tuple[str, NDArray[np.float32]] | None] = queue.Queue(maxsize=2)

        def _synthesize_ahead() -> None:
            assert self._kokoro is not None
            try:
                for raw_sentence in sentences:
                    if self._stop_event.is_set():
                        break
                    spoken = clean_for_speech(raw_sentence)
                    if not spoken:
                        continue
                    samples, _ = self._kokoro.create(
                        spoken, voice=voice, speed=speed, lang="en-us"
                    )
                    pcm = shape_pcm_chunk(
                        samples,
                        self._sample_rate,
                        fade_ms=3.0,
                        tail_pad_ms=35.0,
                        gain=1.22,
                    )
                    if pcm.size > 0:
                        while not self._stop_event.is_set():
                            try:
                                pcm_queue.put((raw_sentence, pcm), timeout=0.05)
                                break
                            except queue.Full:
                                continue
            finally:
                with contextlib.suppress(queue.Full):
                    pcm_queue.put(None, timeout=0.2)

        synth_thread = threading.Thread(
            target=_synthesize_ahead,
            name="fifi-kokoro-synth",
            daemon=True,
        )
        synth_thread.start()

        player = CallbackAudioPlayer(self._sample_rate * 2, self._stop_event)
        with self._play_lock:
            player.start()
            use_2x = player.sample_rate == self._sample_rate * 2
            try:
                while not self._stop_event.is_set():
                    try:
                        item = pcm_queue.get(timeout=0.04)
                    except queue.Empty:
                        if not synth_thread.is_alive():
                            break
                        continue
                    if item is None:
                        break
                    raw_sentence, chunk = item
                    out_chunk = upsample_2x_cubic(chunk) if use_2x else chunk
                    player.push(out_chunk)
                    if on_chunk_start is not None and not self._stop_event.is_set():
                        on_chunk_start(raw_sentence)

                if not self._stop_event.is_set():
                    player.push(np.zeros(int(player.sample_rate * 0.08), dtype=np.float32))
            finally:
                player.finish_and_close()

        synth_thread.join(timeout=0.5)

    def stop(self) -> None:
        """Interrupt active speech playback immediately."""
        self._stop_event.set()
        self._fallback.stop()
