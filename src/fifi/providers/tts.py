"""TTS provider factory with natural neural voice first and graceful local fallbacks."""

from __future__ import annotations

import importlib.util

from fifi.config import TTSConfig
from fifi.providers.base import TTSProvider
from fifi.providers.tts_common import WindowsSAPITTSProvider
from fifi.providers.tts_kokoro import KokoroTTSProvider
from fifi.providers.tts_piper import PiperTTSProvider


def _kokoro_installed() -> bool:
    return importlib.util.find_spec("kokoro_onnx") is not None


def build_tts_provider(config: TTSConfig) -> TTSProvider | None:
    """Construct the configured local TTS provider, or None when disabled."""
    if not config.enabled:
        return None
    if config.provider == "sapi":
        return WindowsSAPITTSProvider()
    if config.provider == "piper":
        return PiperTTSProvider(config)
    if config.provider == "kokoro":
        return KokoroTTSProvider(config, fallback=PiperTTSProvider(config))
    # Auto prefers Kokoro-82M natural voice on CPU when available, falling back to Piper -> SAPI.
    if _kokoro_installed() and "-" not in config.voice.strip():
        return KokoroTTSProvider(config, fallback=PiperTTSProvider(config))
    return PiperTTSProvider(config)
