"""Low-CPU local wake-word provider backed by openWakeWord (ONNXRuntime)."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import httpx
import numpy as np
from numpy.typing import NDArray


def default_wakeword_cache_dir() -> Path:
    """Keep ONNX wake-word assets under LocalAppData on C:\\ by default."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "models" / "openwakeword"


def _download_onnx(url: str, dest: Path, timeout_sec: float = 30.0) -> Path:
    """Download a single ONNX asset with explicit timeouts and atomic rename."""
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_suffix(dest.suffix + ".part")
    with (
        httpx.Client(timeout=timeout_sec, follow_redirects=True) as client,
        client.stream("GET", url) as resp,
    ):
        resp.raise_for_status()
        with tmp_path.open("wb") as handle:
            for chunk in resp.iter_bytes(chunk_size=65536):
                handle.write(chunk)
    tmp_path.replace(dest)
    return dest


class OpenWakeWordProvider:
    """Always-on CPU wake-word detector using ONNX models (zero GPU usage)."""

    def __init__(
        self,
        wake_word: str = "hey_jarvis",
        model_path: Path | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        self._wake_word = wake_word
        self._model_path = model_path
        self._cache_dir = cache_dir or default_wakeword_cache_dir()
        self._lock = threading.Lock()
        self._model: object | None = None
        self._model_key: str = wake_word

    @property
    def wake_word(self) -> str:
        return self._wake_word

    def ensure_loaded(self) -> None:
        """Load the ONNX wake-word model, downloading missing ONNX weights safely."""
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            import openwakeword
            from openwakeword.model import Model

            melspec_url = openwakeword.FEATURE_MODELS["melspectrogram"]["download_url"].replace(
                ".tflite", ".onnx"
            )
            embed_url = openwakeword.FEATURE_MODELS["embedding"]["download_url"].replace(
                ".tflite", ".onnx"
            )
            melspec_path = _download_onnx(melspec_url, self._cache_dir / "melspectrogram.onnx")
            embed_path = _download_onnx(embed_url, self._cache_dir / "embedding_model.onnx")

            if self._model_path is not None:
                wake_path = self._model_path
                self._model_key = self._model_path.stem
            else:
                meta = openwakeword.MODELS.get(self._wake_word)
                if meta is None:
                    supported = ", ".join(sorted(openwakeword.MODELS.keys()))
                    raise ValueError(
                        f"Unknown wake_word {self._wake_word!r}. Built-in options: {supported}. "
                        "Use wake_engine='phrase_vad' for custom names like 'Hey Fifi'."
                    )
                wake_url = meta["download_url"].replace(".tflite", ".onnx")
                wake_path = _download_onnx(wake_url, self._cache_dir / Path(wake_url).name)
                self._model_key = wake_path.stem

            self._model = Model(
                wakeword_models=[str(wake_path)],
                inference_framework="onnx",
                melspec_model_path=str(melspec_path),
                embedding_model_path=str(embed_path),
            )
            models_dict = getattr(self._model, "models", {})
            if models_dict:
                self._model_key = next(iter(models_dict.keys()))

    def predict(self, audio_int16: NDArray[np.int16]) -> float:
        """Return wake-word confidence in [0.0, 1.0] for an 80 ms (1280-sample) int16 frame."""
        self.ensure_loaded()
        with self._lock:
            assert self._model is not None
            scores: dict[str, float] = self._model.predict(audio_int16)  # type: ignore[attr-defined]
        if self._model_key in scores:
            return float(scores[self._model_key])
        if scores:
            return float(max(scores.values()))
        return 0.0

    def reset(self) -> None:
        """Clear internal rolling audio buffers after a detection trigger."""
        if self._model is None:
            return
        with self._lock:
            reset_fn = getattr(self._model, "reset", None)
            if callable(reset_fn):
                reset_fn()
