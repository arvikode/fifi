"""TTS provider factory with natural neural voice first and graceful local fallbacks."""

from __future__ import annotations

import importlib.util

from fifi.config import TTSConfig
from fifi.providers.base import TTSProvider
from fifi.providers.tts_common import WindowsSAPITTSProvider
from fifi.providers.tts_kokoro import KokoroTTSProvider


def _kokoro_installed() -> bool:
    return importlib.util.find_spec("kokoro_onnx") is not None


def build_tts_provider(config: TTSConfig) -> TTSProvider | None:
    """Construct the configured local offline TTS provider, or None when disabled."""
    if not config.enabled:
        return None
    if config.provider == "sapi" or not _kokoro_installed():
        return WindowsSAPITTSProvider()
    return KokoroTTSProvider(config, fallback=WindowsSAPITTSProvider())
