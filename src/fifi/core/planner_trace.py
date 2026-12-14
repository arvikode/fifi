"""Structured planner trace events for live debugging and inspection."""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fifi.core.redaction import redact_payload, redact_text

TracePhase = Literal[
    "task_started",
    "sending",
    "planned",
    "action_started",
    "action_finished",
    "task_finished",
    "error",
]
ActionTraceStatus = Literal["planned", "running", "ok", "failed"]


_PHASE_MAP: dict[str, TracePhase] = {
    "task_started": "task_started",
    "sending": "sending",
    "planned": "planned",
    "action_started": "action_started",
    "action_finished": "action_finished",
    "task_finished": "task_finished",
    "error": "error",
}
_ACTION_STATUS_MAP: dict[str, ActionTraceStatus] = {
    "planned": "planned",
    "running": "running",
    "ok": "ok",
    "failed": "failed",
}


def compact_text(text: str, max_chars: int = 180) -> str:
    """Collapse whitespace and clip long strings cleanly for short-form views."""
    cleaned = " ".join((text or "").split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."


@dataclass(frozen=True, slots=True)
class PlannerImageArtifact:
    """An image sent to or returned from the planner/harness."""

    label: str
    jpeg_bytes: bytes
    width: int = 0
    height: int = 0

    @property
    def size_kb(self) -> float:
        """Payload size in kibibytes."""
        return round(len(self.jpeg_bytes) / 1024.0, 1)


@dataclass(frozen=True, slots=True)
class PlannerActionTrace:
    """One planned or executed harness step inside a planner turn."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    expect: str = ""
    status: ActionTraceStatus = "planned"
    ok: bool | None = None
    output: str = ""
    world_summary: str = ""
    attempts: int = 1
    duration_ms: float = 0.0
    after_image: PlannerImageArtifact | None = None


@dataclass(frozen=True, slots=True)
class PlannerTraceEvent:
    """One live lifecycle snapshot from the planner/executor boundary."""

    task_id: str
    turn_index: int
    phase: TracePhase
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    goal: str = ""
    user_answer: str | None = None
    model: str = ""
    provider: str = ""
    sent_summary: str = ""
    sent_text: str = ""
    sent_payload_json: str = ""
    sent_images: tuple[PlannerImageArtifact, ...] = ()
    thinking_short: str = ""
    thinking_full: str = ""
    received_short: str = ""
    received_raw: str = ""
    decision_kind: str = ""
    decision_summary: str = ""
    question: str = ""
    options: tuple[str, ...] = ()
    actions: tuple[PlannerActionTrace, ...] = ()
    task_state: str = ""
    latency_ms: float = 0.0
    error: str = ""


PlannerTraceSink = Callable[[PlannerTraceEvent], None]


def _encode_image(img: PlannerImageArtifact) -> dict[str, Any]:
    return {
        "label": img.label,
        "width": img.width,
        "height": img.height,
        "jpeg_b64": base64.b64encode(img.jpeg_bytes).decode("ascii"),
    }


def _decode_image(raw: Any) -> PlannerImageArtifact | None:
    if not isinstance(raw, dict):
        return None
    b64 = raw.get("jpeg_b64")
    if not isinstance(b64, str) or not b64:
        return None
    try:
        jpeg_bytes = base64.b64decode(b64.encode("ascii"))
    except Exception:
        return None
    return PlannerImageArtifact(
        label=str(raw.get("label") or "Image"),
        jpeg_bytes=jpeg_bytes,
        width=int(raw.get("width") or 0),
        height=int(raw.get("height") or 0),
    )


def trace_event_to_json(event: PlannerTraceEvent) -> str:
    """Serialize and redact a trace event to one JSON line for IPC/logging."""
    safe_actions: list[dict[str, Any]] = []
    for action in event.actions:
        item: dict[str, Any] = {
            "tool": action.tool,
            "args": redact_payload(action.args),
            "expect": redact_text(action.expect),
            "status": action.status,
            "ok": action.ok,
            "output": redact_text(action.output),
            "world_summary": redact_text(action.world_summary),
            "attempts": action.attempts,
            "duration_ms": action.duration_ms,
        }
        if action.after_image is not None:
            item["after_image"] = _encode_image(action.after_image)
        safe_actions.append(item)

    payload: dict[str, Any] = {
        "task_id": event.task_id,
        "turn_index": event.turn_index,
        "phase": event.phase,
        "timestamp": event.timestamp.isoformat(),
        "goal": redact_text(event.goal),
        "user_answer": redact_text(event.user_answer) if event.user_answer else None,
        "model": event.model,
        "provider": event.provider,
        "sent_summary": redact_text(event.sent_summary),
        "sent_text": redact_text(event.sent_text),
        "sent_payload_json": redact_text(event.sent_payload_json),
        "sent_images": [_encode_image(img) for img in event.sent_images],
        "thinking_short": redact_text(event.thinking_short),
        "thinking_full": redact_text(event.thinking_full),
        "received_short": redact_text(event.received_short),
        "received_raw": redact_text(event.received_raw),
        "decision_kind": event.decision_kind,
        "decision_summary": redact_text(event.decision_summary),
        "question": redact_text(event.question),
        "options": [redact_text(opt) for opt in event.options],
        "actions": safe_actions,
        "task_state": event.task_state,
        "latency_ms": event.latency_ms,
        "error": redact_text(event.error),
    }
    return json.dumps(payload, ensure_ascii=False)


def trace_event_from_json(raw: str) -> PlannerTraceEvent:
    """Deserialize a ``PlannerTraceEvent`` produced by ``trace_event_to_json``."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Trace event payload must be a JSON object.")

    ts_raw = str(data.get("timestamp") or "")
    try:
        ts = datetime.fromisoformat(ts_raw) if ts_raw else datetime.now(UTC)
    except ValueError:
        ts = datetime.now(UTC)

    sent_images = tuple(
        img
        for item in (data.get("sent_images") or [])
        if (img := _decode_image(item)) is not None
    )

    actions: list[PlannerActionTrace] = []
    for raw_act in data.get("actions") or []:
        if not isinstance(raw_act, dict):
            continue
        status: ActionTraceStatus = _ACTION_STATUS_MAP.get(
            str(raw_act.get("status") or "planned"),
            "planned",
        )
        ok_val = raw_act.get("ok")
        actions.append(
            PlannerActionTrace(
                tool=str(raw_act.get("tool") or ""),
                args=dict(raw_act.get("args") or {}),
                expect=str(raw_act.get("expect") or ""),
                status=status,
                ok=bool(ok_val) if ok_val is not None else None,
                output=str(raw_act.get("output") or ""),
                world_summary=str(raw_act.get("world_summary") or ""),
                attempts=int(raw_act.get("attempts") or 1),
                duration_ms=float(raw_act.get("duration_ms") or 0.0),
                after_image=_decode_image(raw_act.get("after_image")),
            )
        )

    phase: TracePhase = _PHASE_MAP.get(
        str(data.get("phase") or "planned"),
        "planned",
    )
    return PlannerTraceEvent(
        task_id=str(data.get("task_id") or "task"),
        turn_index=int(data.get("turn_index") or 0),
        phase=phase,
        timestamp=ts,
        goal=str(data.get("goal") or ""),
        user_answer=(
            str(data["user_answer"]) if data.get("user_answer") is not None else None
        ),
        model=str(data.get("model") or ""),
        provider=str(data.get("provider") or ""),
        sent_summary=str(data.get("sent_summary") or ""),
        sent_text=str(data.get("sent_text") or ""),
        sent_payload_json=str(data.get("sent_payload_json") or ""),
        sent_images=sent_images,
        thinking_short=str(data.get("thinking_short") or ""),
        thinking_full=str(data.get("thinking_full") or ""),
        received_short=str(data.get("received_short") or ""),
        received_raw=str(data.get("received_raw") or ""),
        decision_kind=str(data.get("decision_kind") or ""),
        decision_summary=str(data.get("decision_summary") or ""),
        question=str(data.get("question") or ""),
        options=tuple(str(o) for o in (data.get("options") or ())),
        actions=tuple(actions),
        task_state=str(data.get("task_state") or ""),
        latency_ms=float(data.get("latency_ms") or 0.0),
        error=str(data.get("error") or ""),
    )


def send_trace_to_pipe(
    event: PlannerTraceEvent,
    *,
    pipe_name: str = "fifi-planner-debug-trace",
    timeout_ms: int = 300,
) -> bool:
    """Best-effort send one serialized trace event to an open Fifi Planner Debug window."""
    line = (trace_event_to_json(event) + "\n").encode("utf-8")
    try:
        from PySide6.QtCore import QCoreApplication, QThread
        from PySide6.QtNetwork import QLocalSocket
    except Exception:
        app = None
    else:
        app = QCoreApplication.instance()

    if app is None and os.name == "nt":
        try:
            with Path(rf"\\.\pipe\{pipe_name}").open("wb") as pipe:
                pipe.write(line)
                pipe.flush()
            return True
        except OSError:
            return False

    try:
        import time

        from PySide6.QtCore import QCoreApplication, QThread
        from PySide6.QtNetwork import QLocalSocket
    except Exception:
        return False

    sock = QLocalSocket()
    sock.connectToServer(pipe_name)
    if not sock.waitForConnected(timeout_ms):
        return False

    same_qt_thread = app is not None and QThread.currentThread() == app.thread()
    try:
        sock.write(line)
        if same_qt_thread:
            assert app is not None
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while sock.bytesToWrite() > 0 and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            sock.disconnectFromServer()
            for _ in range(10):
                app.processEvents()
        else:
            if sock.bytesToWrite() > 0:
                sock.waitForBytesWritten(timeout_ms)
            sock.disconnectFromServer()
            if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
                sock.waitForDisconnected(timeout_ms)
        return True
    finally:
        if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            sock.disconnectFromServer()
