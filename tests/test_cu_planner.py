"""Tests for the Computer Use planner adapter."""

from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace
from typing import Any

from PIL import Image

from fifi.core.cu_planner import (
    ChatCompletionsPlanner,
    ComputerUsePlanner,
    parse_planner_reply,
)
from fifi.core.task_loop import ActionStep, StepEvidence
from fifi.providers import computer_use_gemini as computer_use_module
from fifi.providers.computer_use_gemini import (
    ComputerUseResult,
    GeminiComputerUseProvider,
    execute_computer_use_action,
)


class FakeProvider:
    def __init__(self, result: ComputerUseResult | Exception) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def plan_action(
        self,
        screenshot: bytes,
        user_prompt: str,
        viewport_width: int,
        viewport_height: int,
        *,
        previous_actions: list[ComputerUseResult] | None = None,
    ) -> ComputerUseResult:
        self.calls.append(
            {
                "screenshot": screenshot,
                "prompt": user_prompt,
                "width": viewport_width,
                "height": viewport_height,
                "previous": list(previous_actions or []),
            }
        )
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _capture() -> SimpleNamespace:
    return SimpleNamespace(jpeg_bytes=b"\xff\xd8screen", width=1920, height=1080)


class _FakeLiveSocket:
    def __init__(self, packets: list[dict[str, Any]]) -> None:
        self.packets = iter(packets)
        self.sent: list[str] = []

    def __enter__(self) -> _FakeLiveSocket:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def send(self, message: str) -> None:
        self.sent.append(message)

    def recv(self, *, timeout: float) -> str:
        assert timeout > 0
        return json.dumps(next(self.packets))


def _valid_jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buffer, format="JPEG")
    return buffer.getvalue()


def test_click_action_maps_to_normalized_harness_step() -> None:
    provider = FakeProvider(
        ComputerUseResult(
            action="mouse_click",
            intent="Click Compose",
            x_norm=0.5,
            y_norm=0.25,
            button="left",
            clicks=1,
        )
    )
    planner = ComputerUsePlanner(provider, _capture)  # type: ignore[arg-type]
    decision = planner.decide("compose an email", [], None)

    assert decision.kind == "steps"
    step = decision.steps[0]
    assert step.tool == "click_screen"
    assert step.args["x"] == 500
    assert step.args["y"] == 250
    assert step.args["label"] == "Click Compose"
    assert provider.calls[0]["screenshot"] == b"\xff\xd8screen"
    assert "TASK: compose an email" in provider.calls[0]["prompt"]


def test_planner_refreshes_context_before_capturing_screen() -> None:
    events: list[str] = []
    provider = FakeProvider(
        ComputerUseResult(action="wait", intent="Inspect current browser state")
    )

    def capture() -> SimpleNamespace:
        events.append("capture")
        return _capture()

    def context(_goal: str) -> str:
        events.append("context")
        return "LIVE BROWSER STATE: profile chooser is visible"

    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        capture,
        context_fn=context,
    )

    planner.decide("continue in the browser", [], None)

    assert events == ["context", "capture"]
    assert "profile chooser is visible" in provider.calls[0]["prompt"]


def test_typing_and_keypress_map_to_tools() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="type_text", intent="Type", text="hello")),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("type", [], None)
    assert decision.steps[0].tool == "type_text"
    assert decision.steps[0].args["text"] == "hello"

    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="key_press", intent="Save", key="ctrl+s")),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("save", [], None)
    assert decision.steps[0].tool == "press_hotkey"
    assert decision.steps[0].args["keys"] == "ctrl+s"

    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="key_press",
                intent="Open Chrome",
                key="win",
                text="Google Chrome",
            )
        ),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("open Chrome", [], None)
    assert decision.steps[0].tool == "window_control"
    assert decision.steps[0].args == {"action": "open", "app_name": "Google Chrome"}


def test_completion_and_safety_states() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="wait", intent="All done", is_complete=True)),
        _capture,  # type: ignore[arg-type]
    )
    first_decision = planner.decide("finish", [], None)
    assert first_decision.kind == "steps"
    assert first_decision.steps[0].tool == "inspect_screen"
    inspected = StepEvidence(
        ActionStep("inspect_screen"),
        ok=True,
        output="Fresh screen captured.",
    )
    assert planner.decide("finish", [inspected], None).kind == "done"

    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="mouse_click",
                intent="Delete everything",
                safety_decision="require_confirmation",
                safety_category="destructive",
            )
        ),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("delete", [], None)
    assert decision.kind == "needs_user"
    assert decision.options == ("yes", "no")


def test_planner_turns_visible_user_choice_into_question() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="ask_user",
                intent="Several browser profiles are visible.",
                question="Which profile should I use?",
                options=("Work", "Personal"),
            )
        ),
        _capture,  # type: ignore[arg-type]
    )

    decision = planner.decide("open Gmail", [], None)

    assert decision.kind == "needs_user"
    assert decision.question == "Which profile should I use?"
    assert decision.options == ("Work", "Personal")


def test_provider_failure_pauses_instead_of_looping() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(RuntimeError("429 rate limit")),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("draw", [], None)
    assert decision.kind == "needs_user"
    assert "429 rate limit" in decision.summary


def test_gmail_task_focuses_browser_before_planning() -> None:
    provider = FakeProvider(
        ComputerUseResult(action="mouse_click", intent="Click Chat", x_norm=0.1, y_norm=0.2)
    )
    foreground = ["github.exe"]
    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        _capture,
        foreground_fn=lambda: foreground[0],
        target_browser="chrome",
    )

    decision = planner.decide("Navigate to Chat in Gmail", [], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "window_control"
    assert decision.steps[0].args == {"action": "open", "app_name": "chrome"}
    assert provider.calls == []


def test_gmail_task_rechecks_browser_focus_after_planning() -> None:
    foreground = ["chrome.exe"]

    class _FocusChangingProvider(FakeProvider):
        def plan_action(
            self,
            screenshot: bytes,
            user_prompt: str,
            viewport_width: int,
            viewport_height: int,
            *,
            previous_actions: list[ComputerUseResult] | None = None,
        ) -> ComputerUseResult:
            result = super().plan_action(
                screenshot,
                user_prompt,
                viewport_width,
                viewport_height,
                previous_actions=previous_actions,
            )
            foreground[0] = "github.exe"
            return result

    provider = _FocusChangingProvider(
        ComputerUseResult(action="wait", intent="Chat is open", is_complete=True)
    )
    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        _capture,
        foreground_fn=lambda: foreground[0],
        target_browser="chrome",
    )

    decision = planner.decide("Navigate to Chat in Gmail", [], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "window_control"
    assert decision.steps[0].args == {"action": "open", "app_name": "chrome"}
    assert len(provider.calls) == 1


def test_gmail_click_step_requires_target_browser_foreground() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="mouse_click",
                intent="Click Chat",
                x_norm=0.1,
                y_norm=0.2,
            )
        ),
        _capture,  # type: ignore[arg-type]
        foreground_fn=lambda: "chrome.exe",
        target_browser="chrome",
    )

    decision = planner.decide("Navigate to Chat in Gmail", [], None)

    assert decision.steps[0].tool == "click_screen"
    assert decision.steps[0].required_foreground == "chrome"


def test_computer_use_provider_uses_live_websocket_function_call(
    monkeypatch: Any,
) -> None:
    jpeg = _valid_jpeg()
    socket = _FakeLiveSocket(
        [
            {"setupComplete": {}},
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "call-1",
                            "name": "plan_action",
                            "args": {
                                "action": "click_at",
                                "intent": "Click Chat",
                                "x": 60,
                                "y": 260,
                            },
                        }
                    ]
                }
            },
        ]
    )
    connect_args: list[tuple[str, float]] = []

    def connect(api_key: str, timeout: float) -> _FakeLiveSocket:
        connect_args.append((api_key, timeout))
        return socket

    monkeypatch.setattr(computer_use_module, "_connect_live_websocket", connect)
    provider = GeminiComputerUseProvider(api_key="test-key", model="gemini-4-live")

    result = provider.plan_action(jpeg, "Navigate to Chat in Gmail", 1920, 1080)

    assert connect_args == [("test-key", 30.0)]
    assert result.action == "mouse_click"
    assert result.intent == "Click Chat"
    assert result.x_norm == 0.06
    assert result.y_norm == 0.26
    setup = json.loads(socket.sent[0])["setup"]
    assert setup["model"] == "models/gemini-4-live"
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert setup["tools"][0]["functionDeclarations"][0]["name"] == "plan_action"
    video = json.loads(socket.sent[1])["realtimeInput"]["video"]
    assert video["mimeType"] == "image/jpeg"
    assert base64.b64decode(video["data"])
    assert "Navigate to Chat in Gmail" in json.loads(socket.sent[2])["realtimeInput"]["text"]
    assert json.loads(socket.sent[3])["toolResponse"]["functionResponses"][0]["id"] == "call-1"


def test_provider_maps_ask_user_with_visible_options(
    monkeypatch: Any,
) -> None:
    socket = _FakeLiveSocket(
        [
            {"setupComplete": {}},
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "choice-1",
                            "name": "plan_action",
                            "args": {
                                "action": "ask_user",
                                "intent": "A profile choice is required.",
                                "question": "Which profile should I use?",
                                "options": ["Work", "Personal"],
                            },
                        }
                    ]
                }
            },
        ]
    )
    monkeypatch.setattr(
        computer_use_module,
        "_connect_live_websocket",
        lambda _api_key, _timeout: socket,
    )
    provider = GeminiComputerUseProvider(api_key="test-key", model="gemini-4-live")

    result = provider.plan_action(_valid_jpeg(), "Open Gmail", 1920, 1080)

    assert result.action == "ask_user"
    assert result.question == "Which profile should I use?"
    assert result.options == ("Work", "Personal")
    setup = json.loads(socket.sent[0])["setup"]
    declaration = setup["tools"][0]["functionDeclarations"][0]
    assert "ask_user" in declaration["parameters"]["properties"]["action"]["enum"]


def test_computer_use_provider_rejects_live_turn_without_action(
    monkeypatch: Any,
) -> None:
    socket = _FakeLiveSocket(
        [
            {"setupComplete": {}},
            {"serverContent": {"turnComplete": True}},
        ]
    )
    monkeypatch.setattr(
        computer_use_module,
        "_connect_live_websocket",
        lambda _api_key, _timeout: socket,
    )
    provider = GeminiComputerUseProvider(api_key="test-key", model="gemini-4-live")

    try:
        provider.plan_action(_valid_jpeg(), "Navigate to Chat", 1920, 1080)
    except RuntimeError as exc:
        assert "without calling plan_action" in str(exc)
    else:
        raise AssertionError("A text-only completion must not count as a planned action.")


def test_open_app_action_uses_app_launcher(monkeypatch: Any) -> None:
    import sys

    opened: list[str] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "fifi.tools.apps.open_desktop_app",
        lambda app_name: opened.append(app_name) or f"Switched to {app_name}.",
    )

    result = execute_computer_use_action(
        ComputerUseResult(
            action="key_press",
            intent="Open Chrome",
            key="win",
            text="Google Chrome",
        ),
        viewport_width=1920,
        viewport_height=1080,
    )

    assert result == {"success": True, "error": None}
    assert opened == ["Google Chrome"]


def test_evidence_is_included_in_the_planner_prompt() -> None:
    provider = FakeProvider(ComputerUseResult(action="wait", intent="Look", is_complete=True))
    planner = ComputerUsePlanner(provider, _capture)  # type: ignore[arg-type]
    step = ActionStep("click_screen", {"x": 1, "y": 2}, expect="clicked")
    evidence = [
        StepEvidence(step=step, ok=False, output="[WARN: unchanged]", world_summary="Paint")
    ]
    planner.decide("draw a dog", evidence, "try again")

    prompt = provider.calls[0]["prompt"]
    assert "PREVIOUS STEPS:" in prompt
    assert "[FAILED] click_screen" in prompt
    assert "state: Paint" in prompt
    assert "USER ANSWER: try again" in prompt


def test_parse_planner_reply_maps_actions() -> None:
    click = parse_planner_reply('{"action":"click","x":500,"y":250,"reason":"Compose"}')
    assert click.steps[0].tool == "click_screen"
    assert click.steps[0].args["x"] == 500
    assert click.steps[0].args["y"] == 250

    typed = parse_planner_reply('{"action":"type","text":"hello"}')
    assert typed.steps[0].tool == "type_text"
    assert typed.steps[0].args["text"] == "hello"

    hotkey = parse_planner_reply('{"action":"hotkey","keys":"ctrl+s"}')
    assert hotkey.steps[0].tool == "press_hotkey"

    scroll = parse_planner_reply('{"action":"scroll","direction":"up"}')
    assert scroll.steps[0].args["direction"] == "up"

    drag = parse_planner_reply(
        '{"action":"drag","x":100,"y":200,"end_x":300,"end_y":400}'
    )
    assert drag.steps[0].args["start_x"] == 100
    assert drag.steps[0].args["end_y"] == 400

    done = parse_planner_reply('{"action":"done","reason":"finished"}')
    assert done.kind == "done"

    ask = parse_planner_reply(
        '{"action":"ask_user","question":"Save or discard?","options":["save","discard"]}'
    )
    assert ask.kind == "needs_user"
    assert ask.options == ("save", "discard")

    assert parse_planner_reply("no json here").kind == "failed"
    assert parse_planner_reply('{"action":"teleport"}').kind == "failed"


def test_chat_planner_sends_screenshot_and_parses_reply() -> None:
    seen: list[list[dict[str, Any]]] = []

    def complete(messages: list[dict[str, Any]]) -> str:
        seen.append(messages)
        return '{"action":"hotkey","keys":"ctrl+s","reason":"save"}'

    planner = ChatCompletionsPlanner(complete, _capture)  # type: ignore[arg-type]
    decision = planner.decide("save the drawing", [], None)

    assert decision.steps[0].tool == "press_hotkey"
    content = seen[0][0]["content"]
    assert content[0]["type"] == "text"
    assert "save the drawing" in content[0]["text"]
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_chat_planner_reports_provider_failure() -> None:
    def complete(_messages: list[dict[str, Any]]) -> str:
        raise RuntimeError("429 rate limit")

    decision = ChatCompletionsPlanner(complete, _capture).decide("draw", [], None)  # type: ignore[arg-type]
    assert decision.kind == "needs_user"
    assert "429 rate limit" in decision.summary


def test_cu_planner_includes_memory_context() -> None:
    provider = FakeProvider(ComputerUseResult(action="wait", intent="Look", is_complete=True))
    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        _capture,
        context_fn=lambda goal: f"preference for {goal}: dark mode",
    )
    planner.decide("open paint", [], None)
    prompt = provider.calls[0]["prompt"]
    assert "MEMORY CONTEXT" in prompt
    assert "preference for open paint: dark mode" in prompt


def test_chat_planner_includes_memory_context() -> None:
    seen: list[list[dict[str, Any]]] = []

    def complete(messages: list[dict[str, Any]]) -> str:
        seen.append(messages)
        return '{"action":"done"}'

    planner = ChatCompletionsPlanner(
        complete,
        _capture,  # type: ignore[arg-type]
        context_fn=lambda _goal: "user always saves with Ctrl+S",
    )
    planner.decide("save the drawing", [], None)
    assert "user always saves with Ctrl+S" in seen[0][0]["content"][0]["text"]
