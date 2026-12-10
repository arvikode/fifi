"""Provider protocols for voice and computer use."""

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
from fifi.providers.tts_common import CallbackAudioPlayer, StreamingCubicUpsampler

__all__ = [
    "CallbackAudioPlayer",
    "ChatMessage",
    "LLMProvider",
    "LLMResponse",
    "STTProvider",
    "STTResult",
    "StreamingCubicUpsampler",
    "TTSProvider",
    "ToolCall",
    "ToolDefinition",
    "VADGate",
    "WakeWordProvider",
]
