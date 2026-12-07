"""Local speech-to-text provider backed by faster-whisper (CTranslate2)."""

from __future__ import annotations

import math
import os
import re
import threading
import time
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from fifi.config import STTConfig
from fifi.providers.base import STTResult

_WHISPER_HALLUCINATION_RE = re.compile(
    r"^(?:\[music\]|\(music\)|\[applause\]|\(singing\)|♪+|thanks for watching[.!]*|you[.!]*)$",
    re.IGNORECASE,
)


def default_whisper_cache_dir() -> Path:
    """Keep Whisper model downloads under LocalAppData on C:\\ by default."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "models" / "whisper"


class FasterWhisperSTTProvider:
    """Thread-safe local STT provider using quantized CTranslate2 Whisper models."""

    def __init__(self, config: STTConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._model: object | None = None

    def ensure_loaded(self) -> None:
        """Load the Whisper model into memory (offline cache first, download if missing)."""
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from faster_whisper import WhisperModel

            download_root = self._config.download_root or default_whisper_cache_dir()
            download_root.mkdir(parents=True, exist_ok=True)
            try:
                self._model = WhisperModel(
                    self._config.model_size,
                    device=self._config.device,
                    compute_type=self._config.compute_type,
                    cpu_threads=self._config.cpu_threads,
                    download_root=str(download_root),
                    local_files_only=True,
                )
            except Exception:
                self._model = WhisperModel(
                    self._config.model_size,
                    device=self._config.device,
                    compute_type=self._config.compute_type,
                    cpu_threads=self._config.cpu_threads,
                    download_root=str(download_root),
                    local_files_only=False,
                )

    def transcribe(
        self,
        audio: NDArray[np.float32],
        sample_rate: int = 16000,
    ) -> STTResult:
        """Transcribe a mono float32 waveform normalized to [-1.0, 1.0]."""
        if audio.size == 0:
            return STTResult(text="", language=self._config.language or "en", latency_ms=0.0)
        if sample_rate != 16000:
            raise ValueError(f"FasterWhisperSTTProvider requires 16000 Hz audio, got {sample_rate}")

        self.ensure_loaded()
        started = time.perf_counter()
        with self._lock:
            assert self._model is not None
            segments_iter, info = self._model.transcribe(  # type: ignore[attr-defined]
                audio,
                language=self._config.language,
                beam_size=self._config.beam_size,
                repetition_penalty=1.12,
                no_repeat_ngram_size=3,
                max_new_tokens=72,
                vad_filter=self._config.vad_filter,
                vad_parameters={"min_silence_duration_ms": 450},
                condition_on_previous_text=False,
                initial_prompt=self._config.initial_prompt,
                hotwords=self._config.hotwords,
            )
            segment_texts: list[str] = []
            logprobs: list[float] = []
            for seg in segments_iter:
                seg_txt = seg.text.strip()
                if not seg_txt:
                    continue
                no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
                avg_lp = float(getattr(seg, "avg_logprob", -0.3) or -0.3)
                if _WHISPER_HALLUCINATION_RE.match(seg_txt) and no_speech > 0.45:
                    continue
                if avg_lp < -0.95:
                    continue
                if no_speech > 0.72 and avg_lp < -0.9 and len(seg_txt.split()) <= 5:
                    continue
                segment_texts.append(seg_txt)
                logprobs.append(avg_lp)

        latency_ms = (time.perf_counter() - started) * 1000.0
        full_text = " ".join(segment_texts).strip()
        detected_lang = getattr(info, "language", None) or self._config.language or "en"
        lang_prob = float(getattr(info, "language_probability", 1.0) or 1.0)
        lp_conf = math.exp(sum(logprobs) / len(logprobs)) if logprobs else 1.0
        prob = max(0.0, min(1.0, min(lang_prob, lp_conf)))
        return STTResult(
            text=full_text,
            language=detected_lang,
            confidence=prob,
            latency_ms=latency_ms,
            segments=segment_texts,
        )
