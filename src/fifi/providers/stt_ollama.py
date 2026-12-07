"""Local Gemma multimodal audio-to-text provider backed by Ollama /api/chat."""

from __future__ import annotations

import base64
import contextlib
import io
import re
import time
import wave
from collections.abc import Callable

import httpx
import numpy as np
from numpy.typing import NDArray

from fifi.config import STTConfig
from fifi.providers.base import STTProvider, STTResult
from fifi.providers.llm_openai import _ollama_root

_PREFIX_CLEAN_RE = re.compile(
    r"^(?:transcription|transcript|spoken words|user said)\s*:\s*",
    re.IGNORECASE,
)


def trim_dead_silence(
    audio: NDArray[np.float32],
    sample_rate: int = 16000,
    pad_sec: float = 0.22,
) -> NDArray[np.float32]:
    """Trim long leading/trailing dead air while keeping generous consonant margins."""
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return arr
    peak = float(np.max(np.abs(arr)))
    if peak < 1e-4:
        return arr
    thresh = max(peak * 0.06, 0.0018)
    active = np.flatnonzero(np.abs(arr) >= thresh)
    if active.size == 0:
        return arr
    pad = int(sample_rate * pad_sec)
    start = max(0, int(active[0]) - pad)
    end = min(arr.size, int(active[-1]) + pad + 1)
    return arr[start:end]


def _pcm_to_wav_b64(audio: NDArray[np.float32], sample_rate: int = 16000) -> str:
    arr = trim_dead_silence(np.asarray(audio, dtype=np.float32).reshape(-1), sample_rate)
    pcm_i16 = np.clip(arr * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_i16.tobytes())
    return base64.b64encode(buf.getvalue()).decode("ascii")


def sanitize_gemma_transcript(raw: str) -> str:
    """Normalize Gemma transcription output and drop non-English TV scripts cleanly."""
    cleaned = (
        raw.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .strip()
    )
    cleaned = _PREFIX_CLEAN_RE.sub("", cleaned).strip().strip('"\'').strip()
    if not cleaned:
        return ""
    if cleaned.upper() in {"EMPTY", "[EMPTY]", "[NO_SPEECH]", "NONE"}:
        return ""
    # Reject non-Latin TV/background transcripts (e.g. Tamil/Hindi script) cleanly.
    if not cleaned.isascii():
        return ""
    return cleaned


class GemmaAudioSTTProvider:
    """Transcribes speech directly with Gemma 4 audio via Ollama `/api/chat` (`0` swap)."""

    supports_streaming_interim: bool = False

    def __init__(
        self,
        config: STTConfig,
        *,
        base_url: str = "http://127.0.0.1:11434",
        num_ctx: int = 4096,
        keep_alive: str = "10m",
        context_fn: Callable[[], str] | None = None,
        fallback_stt: STTProvider | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._model = config.audio_model
        self._num_ctx = num_ctx
        self._keep_alive = keep_alive
        self._context_fn = context_fn
        self._fallback_stt = fallback_stt
        self._owns_client = client is None
        root = _ollama_root(base_url)
        self._client = client or httpx.Client(
            base_url=root,
            timeout=25.0,
            headers={"Content-Type": "application/json"},
        )

    @property
    def model_name(self) -> str:
        return self._model

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def ensure_loaded(self) -> None:
        """Verify Ollama endpoint health and prepare fallback CPU STT if available."""
        if self._fallback_stt is not None:
            ensure_fb = getattr(self._fallback_stt, "ensure_loaded", None)
            if callable(ensure_fb):
                with contextlib.suppress(Exception):
                    ensure_fb()
        with contextlib.suppress(httpx.HTTPError):
            self._client.get("/api/tags", timeout=3.0)

    def transcribe(
        self,
        audio: NDArray[np.float32],
        sample_rate: int = 16000,
    ) -> STTResult:
        """Transcribe mono 16 kHz float32 audio with live screen context via Gemma 4."""
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if arr.size < int(sample_rate * 0.15):
            return STTResult(text="", language="en", latency_ms=0.0)
        if float(np.max(np.abs(arr))) < 1e-4:
            return STTResult(text="", language="en", latency_ms=0.0)

        ctx = ""
        if self._context_fn is not None:
            with contextlib.suppress(Exception):
                raw_ctx = self._context_fn().strip()
                if raw_ctx:
                    ctx = f" Screen context: {raw_ctx}."

        prompt = (
            "Transcribe ONLY the exact clear English words spoken in this audio clip"
            f"{ctx}. Output plain ASCII English text only. "
            "Screen context is ONLY a spelling hint — NEVER read or copy screen titles "
            "unless clearly spoken in the audio. "
            "Do NOT guess, complete cut-off words, or invent unspoken wake words or greetings. "
            "Ignore background TV, faint noise, or unintelligible mumbles. "
            "If there is no clear English speech, output EMPTY."
        )
        payload = {
            "model": self._model,
            "stream": False,
            "think": False,
            "keep_alive": self._keep_alive,
            "options": {
                "temperature": 0.0,
                "num_ctx": self._num_ctx,
                "num_predict": 80,
            },
            "messages": [
                {
                    "role": "user",
                    "content": prompt,
                    "images": [_pcm_to_wav_b64(arr, sample_rate=sample_rate)],
                }
            ],
        }

        started = time.perf_counter()
        try:
            resp = self._client.post("/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
            raw_text = str((data.get("message") or {}).get("content") or "")
            cleaned = sanitize_gemma_transcript(raw_text)
            latency_ms = (time.perf_counter() - started) * 1000.0
            conf = 0.88 if cleaned else 0.0
            return STTResult(
                text=cleaned,
                language="en",
                confidence=conf,
                latency_ms=latency_ms,
                segments=[cleaned] if cleaned else [],
            )
        except Exception:
            if self._fallback_stt is not None:
                return self._fallback_stt.transcribe(arr, sample_rate=sample_rate)
            return STTResult(
                text="",
                language="en",
                confidence=0.0,
                latency_ms=(time.perf_counter() - started) * 1000.0,
            )
