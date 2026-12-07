"""Typed state machine and thread-safe event bus for Fifi."""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class AgentState(StrEnum):
    """Lifecycle states visualized by the desktop overlay."""

    IDLE = "idle"
    LISTENING = "listening"
    TRANSCRIBING = "transcribing"
    THINKING = "thinking"
    SPEAKING = "speaking"
    MUTED = "muted"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class StateChangedEvent:
    """Published whenever the agent transitions between high-level states."""

    state: AgentState
    detail: str = ""
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class AudioLevelEvent:
    """Published at ~25 Hz (40 ms frames) so the UI animates instantaneously."""

    rms: float
    is_speech: bool
    ambient_rms: float = 0.0


@dataclass(frozen=True, slots=True)
class WakeDetectedEvent:
    """Published when 'Hey Fifi', a wake model, or a manual trigger activates listening."""

    trigger: str
    score: float = 1.0


@dataclass(frozen=True, slots=True)
class BargeInEvent:
    """Published when the user starts talking mid-reply to interrupt Fifi immediately."""

    rms: float


@dataclass(frozen=True, slots=True)
class GestureEvent:
    """Published when the CPU vision tracker detects a confirmed 1- or 2-hand gesture."""

    gesture: str
    confidence: float = 1.0
    hand: str = ""
    x: float = 0.0
    y: float = 0.0


@dataclass(frozen=True, slots=True)
class TranscriptEvent:
    """Published for both live interim previews and final utterance transcriptions."""

    text: str
    is_final: bool
    latency_ms: float = 0.0
    language: str = "en"


@dataclass(frozen=True, slots=True)
class ActionEvent:
    """Published when Fifi runs a desktop app, browser, clock, or memory action."""

    kind: str
    detail: str
    outcome: str


@dataclass(frozen=True, slots=True)
class ResponseChunkEvent:
    """Published incrementally while Fifi's spoken/written answer streams live."""

    prompt: str
    text_so_far: str
    model: str = ""


@dataclass(frozen=True, slots=True)
class ResponseEvent:
    """Published when Fifi generates a spoken/text answer for the user."""

    prompt: str
    reply: str
    latency_ms: float = 0.0
    model: str = ""


@dataclass(frozen=True, slots=True)
class ErrorEvent:
    """Published on recoverable subsystem errors."""

    source: str
    message: str


@dataclass(frozen=True, slots=True)
class SafetyChangedEvent:
    """Published when destructive permission flags (e.g. allow_delete) change."""

    allow_delete: bool


EventHandler = Callable[[Any], None]


class EventBus:
    """Lightweight synchronous, thread-safe pub/sub bus decoupled from Qt."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handlers: dict[type[Any], list[EventHandler]] = defaultdict(list)

    def subscribe(self, event_type: type[Any], handler: EventHandler) -> Callable[[], None]:
        """Register a callback for `event_type` and return an unsubscribe callable."""
        with self._lock:
            self._handlers[event_type].append(handler)

        def _unsubscribe() -> None:
            with self._lock:
                handlers = self._handlers.get(event_type)
                if handlers and handler in handlers:
                    handlers.remove(handler)

        return _unsubscribe

    def publish(self, event: Any) -> None:
        """Deliver `event` to all subscribers registered for its exact runtime type."""
        with self._lock:
            handlers = list(self._handlers.get(type(event), ()))
        for handler in handlers:
            handler(event)
