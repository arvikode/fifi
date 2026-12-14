"""Tests for planner trace instrumentation and Fifi Planner Debug overlay."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from fifi.cli import _build_parser
from fifi.config import ComputerUseConfig, FifiConfig, GeminiLiveConfig, MCPConfig
from fifi.core.app import FifiPlannerDebugApp
from fifi.core.cu_planner import ChatCompletionsPlanner, ComputerUsePlanner
from fifi.core.planner_trace import (
    PlannerActionTrace,
    PlannerImageArtifact,
    PlannerTraceEvent,
    send_trace_to_pipe,
    trace_event_from_json,
    trace_event_to_json,
)
from fifi.core.task_loop import TaskLoop
from fifi.core.task_manager import TaskManager
from fifi.providers.computer_use_gemini import (
    ComputerUseCallError,
    GeminiComputerUseProvider,
)
from fifi.tools.fifi_harness import FifiHarness, HarnessStepExecutor, ViewportCapture
from fifi.ui.planner_debug import PlannerDebugWindow, _PlannerTurnCard, _UserMessageBubble


def _make_jpeg(
    width: int = 160, height: int = 90, color: tuple[int, int, int] = (32, 64, 96)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_trace_event_json_roundtrip_and_redaction() -> None:
    jpeg = _make_jpeg(120, 80)
    event = PlannerTraceEvent(
        task_id="task-1",
        turn_index=2,
        phase="planned",
        goal="Open gmail with AIzaSyDummySecretKey1234567890",
        model="gemini-4-live",
        provider="gemini",
        sent_summary="Goal summary",
        sent_text="Full prompt text sk-secret12345678901234567890",
        sent_payload_json='{"prompt": "hi"}',
        sent_images=(PlannerImageArtifact("Viewport Sent", jpeg, 120, 80),),
        thinking_short="Checking Gmail icon",
        thinking_full="I see Chrome open; I should click Chat on the left sidebar.",
        received_short="STEPS: click_screen(x=55, y=272)",
        received_raw='{"functionCall": {"name": "click_at"}}',
        decision_kind="steps",
        decision_summary="Click Chat",
        actions=(
            PlannerActionTrace(
                tool="click_screen",
                args={"x": 55, "y": 272, "label": "Chat"},
                expect="click Chat",
                status="ok",
                ok=True,
                output="Clicked Chat.",
                world_summary="FOREGROUND: Gmail",
                duration_ms=42.5,
                after_image=PlannerImageArtifact("After click_screen", jpeg, 120, 80),
            ),
        ),
        latency_ms=310.0,
    )
    serialized = trace_event_to_json(event)
    assert "AIzaSyDummySecretKey1234567890" not in serialized
    assert "sk-secret12345678901234567890" not in serialized

    restored = trace_event_from_json(serialized)
    assert restored.task_id == "task-1"
    assert restored.turn_index == 2
    assert restored.phase == "planned"
    assert restored.sent_images[0].jpeg_bytes == jpeg
    assert restored.actions[0].tool == "click_screen"
    assert restored.actions[0].after_image is not None
    assert restored.actions[0].after_image.jpeg_bytes == jpeg


class _FakeLiveWs:
    """Minimal synchronous Live WebSocket stub for provider trace tests."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.sent_packets: list[dict[str, Any]] = []

    def __enter__(self) -> _FakeLiveWs:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def send(self, payload: str) -> None:
        self.sent_packets.append(json.loads(payload))

    def recv(self, timeout: float | None = None) -> str:
        del timeout
        if not self._responses:
            raise TimeoutError("no scripted responses left")
        return json.dumps(self._responses.pop(0))


def test_cu_provider_detailed_separates_thought_and_raw_response(monkeypatch: Any) -> None:
    jpeg = _make_jpeg(320, 180)
    fake_ws = _FakeLiveWs(
        [
            {"setupComplete": {}},
            {
                "serverContent": {
                    "modelTurn": {
                        "parts": [
                            {"thought": True, "text": "The Chat icon is at x=55, y=272."},
                        ]
                    }
                },
                "usageMetadata": {"promptTokenCount": 400, "thoughtsTokenCount": 88},
            },
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "call-1",
                            "name": "plan_action",
                            "args": {
                                "action": "click_at",
                                "intent": "Clicking the Chat icon.",
                                "intent_confidence": 95,
                                "understood_intent": "Open Chat in Gmail",
                                "clarification_question": "",
                                "x": 55,
                                "y": 272,
                            },
                        }
                    ]
                }
            },
        ]
    )

    monkeypatch.setattr(
        "fifi.providers.computer_use_gemini._connect_live_websocket",
        lambda *_args, **_kwargs: fake_ws,
    )
    provider = GeminiComputerUseProvider(api_key="dummy-key", model="gemini-4-live")
    exchange = provider.plan_action_detailed(jpeg, "open chat", 1920, 1080)

    assert exchange.result.action == "mouse_click"
    assert exchange.result.intent == "Clicking the Chat icon."
    assert exchange.result.intent_confidence == 95
    assert exchange.thinking_text == "The Chat icon is at x=55, y=272."
    assert "plan_action" in exchange.raw_response_json
    assert "<jpeg:" in exchange.sent_payload_json
    assert exchange.sent_image_jpeg
    assert exchange.usage_metadata.get("thoughtsTokenCount") == 88
    assert fake_ws.sent_packets[-1]["toolResponse"]["functionResponses"][0]["id"] == "call-1"


def test_cu_provider_ws_error_preserves_exchange(monkeypatch: Any) -> None:
    jpeg = _make_jpeg(120, 80)
    fake_ws = _FakeLiveWs(
        [
            {"setupComplete": {}},
            {"error": {"message": "unsupported tool"}},
        ]
    )
    monkeypatch.setattr(
        "fifi.providers.computer_use_gemini._connect_live_websocket",
        lambda *_args, **_kwargs: fake_ws,
    )
    provider = GeminiComputerUseProvider(api_key="dummy-key", model="gemini-4-live")
    try:
        provider.plan_action_detailed(jpeg, "open chat", 1280, 720)
        raise AssertionError("Expected ComputerUseCallError")
    except ComputerUseCallError as exc:
        assert "unsupported tool" in exc.raw_response_json
        assert exc.sent_image_jpeg


def test_cu_and_chat_planners_emit_live_trace_events_through_task_loop() -> None:
    jpeg = _make_jpeg(200, 120)

    def _cap() -> ViewportCapture:
        return ViewportCapture(
            jpeg_bytes=jpeg,
            origin_x=0,
            origin_y=0,
            width=200,
            height=120,
        )

    harness = FifiHarness(
        capture_fn=_cap,
        fg_fn=lambda: (1, "Desktop", "explorer.exe", (0, 0, 200, 120)),
        windows_fn=lambda _own, _limit: ["Desktop"],
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )

    calls = 0

    def complete(_messages: list[dict[str, Any]]) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps(
                {
                    "action": "hotkey",
                    "keys": "esc",
                    "reason": "dismiss menu",
                    "intent_confidence": 95,
                    "understood_intent": "Press Escape key",
                    "clarification_question": "",
                }
            )
        return json.dumps(
            {
                "action": "done",
                "reason": "finished",
                "intent_confidence": 95,
                "understood_intent": "Escape key pressed",
                "clarification_question": "",
            }
        )

    events: list[PlannerTraceEvent] = []
    manager = TaskManager(
        lambda: ChatCompletionsPlanner(
            complete,
            lambda: harness.capture_screen(),
            model_name="test-vision",
            provider_name="openrouter",
        ),
        HarnessStepExecutor(harness),
        on_trace=events.append,
    )
    msg = manager.submit_input("press escape")
    assert msg.startswith("Started task-1")
    result = manager.wait(timeout=5)
    assert result is not None
    phases = [ev.phase for ev in events]
    assert "task_started" in phases
    assert "sending" in phases
    assert "planned" in phases
    assert "action_started" in phases
    assert "action_finished" in phases
    assert "task_finished" in phases
    finished_act = next(ev for ev in events if ev.phase == "action_finished")
    assert finished_act.actions[0].after_image is not None
    assert finished_act.actions[0].after_image.jpeg_bytes == jpeg

    # Verify ComputerUsePlanner trace emission on TaskLoop directly
    # (turn 1 triggers inspect_screen post-action check; turn 2 accepts done).
    cu_events: list[PlannerTraceEvent] = []
    fake_provider = SimpleNamespace(
        _model="gemini-4-live",
        plan_action=lambda *_a, **_kw: SimpleNamespace(
            action="wait",
            intent="Nothing else to do",
            x_norm=None,
            y_norm=None,
            end_x_norm=None,
            end_y_norm=None,
            text=None,
            key=None,
            button="left",
            clicks=1,
            scroll_direction=None,
            scroll_amount=100,
            wait_ms=100,
            safety_decision=None,
            safety_category=None,
            is_complete=True,
            question="",
            options=(),
            intent_confidence=95,
            understood_intent="Check screen state",
            clarification_question="",
        ),
    )
    cu_planner = ComputerUsePlanner(fake_provider, _cap, model_name="gemini-4-live")  # type: ignore[arg-type]
    loop = TaskLoop(cu_planner, HarnessStepExecutor(harness), on_trace=cu_events.append)
    cu_res = loop.run("check screen")
    assert cu_res.state.value == "done"
    assert any(e.phase == "sending" and e.sent_images for e in cu_events)
    assert any(e.phase == "planned" and e.decision_kind == "done" for e in cu_events)


def test_planner_debug_window_input_short_long_toggle_and_images(qtbot: object) -> None:
    win = PlannerDebugWindow(model_name="gemini-4-live", verbose=False)
    qtbot.addWidget(win)  # type: ignore[attr-defined]
    win.show()
    QApplication.processEvents()

    # Must accept keyboard focus so the user can type prompts directly.
    flags = win.windowFlags()
    assert flags & Qt.WindowType.FramelessWindowHint
    assert flags & Qt.WindowType.WindowStaysOnTopHint
    assert not (flags & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert win.windowTitle() == "Fifi Planner Debug"

    submitted: list[str] = []
    win.prompt_submitted.connect(submitted.append)

    win._input.setText("open gmail and click chat")
    win._input.returnPressed.emit()
    QApplication.processEvents()
    assert submitted == ["open gmail and click chat"]
    assert win._input.text() == ""
    assert any(isinstance(w, _UserMessageBubble) for w in win._feed_widgets)

    sent_img = PlannerImageArtifact(
        "Screen (320x180)", _make_jpeg(320, 180, (12, 34, 56)), 320, 180
    )
    post_img = PlannerImageArtifact(
        "After click_screen", _make_jpeg(320, 180, (65, 43, 21)), 320, 180
    )

    win.trace_signal.emit(
        PlannerTraceEvent(
            task_id="task-1",
            turn_index=1,
            phase="task_started",
            goal="open gmail and click chat",
            model="gemini-4-live",
        )
    )
    win.trace_signal.emit(
        PlannerTraceEvent(
            task_id="task-1",
            turn_index=1,
            phase="sending",
            goal="open gmail and click chat",
            model="gemini-4-live",
            sent_summary="SHORT_SENT_SUMMARY",
            sent_text="LONG_FULL_PROMPT_WITH_MEMORY",
            sent_payload_json='{"tools": ["computerUse"]}',
            sent_images=(sent_img,),
        )
    )
    win.trace_signal.emit(
        PlannerTraceEvent(
            task_id="task-1",
            turn_index=1,
            phase="planned",
            goal="open gmail and click chat",
            model="gemini-4-live",
            thinking_short="SHORT_THINKING",
            thinking_full="LONG_DETAILED_REASONING_TOKENS",
            received_short="SHORT_GOT_BACK",
            received_raw='{"raw_candidate": "full_json_payload"}',
            decision_kind="steps",
            decision_summary="Click Chat icon",
            actions=(
                PlannerActionTrace(
                    tool="click_screen",
                    args={"x": 55, "y": 272, "label": "Chat"},
                    expect="click Chat",
                    status="planned",
                ),
            ),
            latency_ms=250.0,
        )
    )
    win.trace_signal.emit(
        PlannerTraceEvent(
            task_id="task-1",
            turn_index=1,
            phase="action_finished",
            actions=(
                PlannerActionTrace(
                    tool="click_screen",
                    args={"x": 55, "y": 272, "label": "Chat"},
                    expect="click Chat",
                    status="ok",
                    ok=True,
                    output="Clicked Chat.\n[VERIFIED: the screen changed]",
                    world_summary="FOREGROUND: Gmail",
                    duration_ms=85.0,
                    after_image=post_img,
                ),
            ),
        )
    )
    win.trace_signal.emit(
        PlannerTraceEvent(
            task_id="task-1",
            turn_index=1,
            phase="task_finished",
            task_state="waiting_for_user",
            question="Which account?",
            options=("work", "personal"),
        )
    )
    QApplication.processEvents()

    cards = [w for w in win._feed_widgets if isinstance(w, _PlannerTurnCard)]
    assert len(cards) == 1
    card = cards[0]

    # Short mode active by default
    assert win.is_verbose is False
    assert card._sent_body.text() == "SHORT_SENT_SUMMARY"
    assert card._think_body.text() == "SHORT_THINKING"
    assert card._recv_body.text() == "SHORT_GOT_BACK"
    assert len(card._sent_image_cards) == 1
    assert not card._sent_image_cards[0]._pixmap.isNull()
    assert card._action_widgets[0]._after_card is not None
    assert not card._action_widgets[0]._after_card._pixmap.isNull()

    # Toggle to Long mode and confirm full details render immediately
    win._long_btn.click()
    QApplication.processEvents()
    assert win.is_verbose is True
    assert "LONG_FULL_PROMPT_WITH_MEMORY" in card._sent_body.text()
    assert "computerUse" in card._sent_body.text()
    assert "LONG_DETAILED_REASONING_TOKENS" in card._think_body.text()
    assert "full_json_payload" in card._recv_body.text()
    assert "FOREGROUND: Gmail" in card._action_widgets[0]._detail.text()

    # Quick-answer option chip submits answer directly
    option_buttons = [
        btn
        for btn in card._options_frame.findChildren(type(win._send_btn))
        if btn.text() == "work"
    ]
    assert len(option_buttons) == 1
    option_buttons[0].click()
    QApplication.processEvents()
    assert submitted[-1] == "work"

    # Toggle back to Short mode
    win._short_btn.click()
    QApplication.processEvents()
    assert win.is_verbose is False
    assert card._sent_body.text() == "SHORT_SENT_SUMMARY"

    win.clear_history()
    QApplication.processEvents()
    assert len(win._feed_widgets) == 0


def test_planner_debug_ipc_pipe_and_cli_flags(qtbot: object, tmp_path: Any) -> None:
    win = PlannerDebugWindow(model_name="gemini-4-live")
    qtbot.addWidget(win)  # type: ignore[attr-defined]
    pipe_name = "fifi-test-planner-pipe"
    assert win.start_ipc_server(pipe_name) is True

    ev = PlannerTraceEvent(
        task_id="agent-1",
        turn_index=1,
        phase="planned",
        goal="Inspect desktop",
        thinking_short="Checking windows first",
        received_short="STEPS: inspect_screen",
        sent_images=(PlannerImageArtifact("Screen", _make_jpeg(80, 60), 80, 60),),
    )
    assert send_trace_to_pipe(ev, pipe_name=pipe_name) is True
    qtbot.waitUntil(lambda: ("agent-1", 1) in win._turn_cards, timeout=2000)  # type: ignore[attr-defined]
    win.stop_ipc_server()

    parser = _build_parser()
    args_run = parser.parse_args(["run", "--planner-debug"])
    assert args_run.planner_debug is True
    args_pd = parser.parse_args(["planner-debug", "--long", "--headless"])
    assert args_pd.command == "planner-debug"
    assert args_pd.long is True
    assert args_pd.headless is True

    cfg = FifiConfig(
        memory_path=tmp_path / "mem.json",
        live=GeminiLiveConfig(enabled=True, api_key="test-key"),
        computer_use=ComputerUseConfig(enabled=True, model="gemini-4-live"),
        mcp=MCPConfig(enabled=False),
    )
    app_inst = FifiPlannerDebugApp(cfg, verbose=True)
    try:
        assert app_inst._core.task_manager is not None
    finally:
        app_inst._core.close()
