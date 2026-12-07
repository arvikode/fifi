"""Model-independent provider protocols and canonical data structures."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, Field


class ToolDefinition(BaseModel):
    """Provider-agnostic tool schema passed to any LLM backend."""

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=dict)


class ToolCall(BaseModel):
    """Normalized tool invocation returned by an LLM."""

    id: str = "call_1"
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatMessage(BaseModel):
    """Normalized conversation turn."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class LLMResponse(BaseModel):
    """Normalized completion returned by any LLMProvider."""

    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    thinking: str = ""
    model: str = ""
    latency_ms: float = 0.0
    raw_usage: dict[str, int] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class STTResult:
    """Normalized transcription output returned by any STTProvider."""

    text: str
    language: str = "en"
    confidence: float = 1.0
    latency_ms: float = 0.0
    segments: list[str] = field(default_factory=list)


@runtime_checkable
class LLMProvider(Protocol):
    """Contract for any local or remote LLM inference backend."""

    def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse: ...

    def healthcheck(self) -> bool: ...


@runtime_checkable
class STTProvider(Protocol):
    """Contract for any speech-to-text backend."""

    def transcribe(
        self,
        audio: NDArray[np.float32],
        sample_rate: int = 16000,
    ) -> STTResult: ...


@runtime_checkable
class WakeWordProvider(Protocol):
    """Contract for always-on low-power ONNX wake-word detectors."""

    @property
    def wake_word(self) -> str: ...

    def predict(self, audio_int16: NDArray[np.int16]) -> float: ...

    def reset(self) -> None: ...


@runtime_checkable
class VADGate(Protocol):
    """Contract for CPU voice-activity detection gating before running STT."""

    def is_speech(self, audio: NDArray[np.float32], sample_rate: int = 16000) -> bool: ...


@runtime_checkable
class TTSProvider(Protocol):
    """Contract for local streaming text-to-speech playback."""

    def speak(self, text: str) -> None: ...

    def speak_stream(self, sentences: Iterator[str]) -> None: ...

    def play_filler(self) -> None: ...

    def stop(self) -> None: ...
