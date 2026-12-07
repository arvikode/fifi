"""Model-independent provider implementations and protocols."""

from fifi.providers.base import (
    ChatMessage,
    LLMProvider,
    LLMResponse,
    STTProvider,
    STTResult,
    ToolCall,
    ToolDefinition,
    TTSProvider,
    VADGate,
    WakeWordProvider,
)
from fifi.providers.llm_openai import OpenAICompatibleLLMProvider
from fifi.providers.stt_ollama import GemmaAudioSTTProvider
from fifi.providers.tts import build_tts_provider
from fifi.providers.tts_common import WindowsSAPITTSProvider
from fifi.providers.tts_kokoro import KokoroTTSProvider
from fifi.providers.tts_piper import PiperTTSProvider
from fifi.providers.wake_phrase import SileroVADGate, match_wake_phrase

__all__ = [
    "ChatMessage",
    "GemmaAudioSTTProvider",
    "KokoroTTSProvider",
    "LLMProvider",
    "LLMResponse",
    "OpenAICompatibleLLMProvider",
    "PiperTTSProvider",
    "STTProvider",
    "STTResult",
    "SileroVADGate",
    "TTSProvider",
    "ToolCall",
    "ToolDefinition",
    "VADGate",
    "WakeWordProvider",
    "WindowsSAPITTSProvider",
    "build_tts_provider",
    "match_wake_phrase",
]
